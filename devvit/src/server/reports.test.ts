import assert from 'node:assert/strict'
import {test} from 'node:test'
import {type Deps, onCommentReport, onPostReport, onPostUpdate, onIncomingMail} from './reports.ts'

const HOOK = 'https://discord.com/api/webhooks/123456/token'

function fakes(opts: {url?: string | undefined; botId?: string; removedBy?: string; responses?: Array<{status: number; retryAfterS?: number} | Error>; thresholds?: {post: number; comment: number}; current?: Map<string, number>} = {}) {
  const kv = new Map<string, number>()
  const sent: unknown[] = []
  const responses = [...(opts.responses ?? [])]
  const sleeps: number[] = []
  const deps: Deps = {
    redis: {
      incrBy: async (k, by) => { const v = (kv.get(k) ?? 0) + by; kv.set(k, v); return v },
      hIncrBy: async (k, f, by) => { const key = `${k}#${f}`; const v = (kv.get(key) ?? 0) + by; kv.set(key, v); return v },
      del: async k => { for (const key of [...kv.keys()]) if (key === k || key.startsWith(`${k}#`)) kv.delete(key) },
      expire: async () => {},
    },
    webhookUrl: async () => ('url' in opts ? opts.url : HOOK),
    thresholds: async () => opts.thresholds ?? {post: 1, comment: 1},
    currentReports: async fullname => opts.current?.get(fullname) ?? null,
    removedBy: async () => opts.removedBy,
    botUserId: async () => opts.botId,
    userName: async id => (id === 't2_u1' ? 'Carol_Example' : null),
    send: async (_url, body) => {
      const next = responses.shift() ?? {status: 204}
      if (next instanceof Error) throw next
      if (next.status < 300) sent.push(body)
      return next
    },
    sleep: async ms => void sleeps.push(ms),
  }
  return {deps, sent, kv, sleeps}
}

const post = (id = 't3_p1') => ({
  post: {id, title: 'A title', selftext: 'body', authorId: 't2_u1', numReports: 1, createdAt: 1_000, permalink: '/r/examplesub/comments/p1/a/'},
  subreddit: {name: 'examplesub'},
  reason: 'Spam',
})
const comment = (id = 't1_c1') => ({
  comment: {id, body: 'hi', author: 't2_u1', numReports: 1, createdAt: 1_000, permalink: '/r/examplesub/comments/p1/a/c1/'},
  subreddit: {name: 'examplesub'},
  reason: 'Rule 1',
})

test('a reported post sends one alert, and more reports on the same item do not repeat it', async () => {
  const f = fakes()
  assert.equal(await onPostReport(post(), f.deps), 'sent')
  assert.equal(await onPostReport(post(), f.deps), 'duplicate')
  assert.equal(f.sent.length, 1)
})

test('a reported comment resolves the author name and sends', async () => {
  const f = fakes()
  assert.equal(await onCommentReport(comment(), f.deps), 'sent')
  const embed = (f.sent[0] as {embeds: Array<{fields: Array<{value: string}>}>}).embeds[0]!
  assert.equal(embed.fields[0]!.value, 'u/Carol_Example')
})

test('no webhook, or one that is not Discord, sends nothing and does not use up the item', async () => {
  const none = fakes({url: undefined})
  assert.equal(await onPostReport(post(), none.deps), 'no-webhook')
  const bad = fakes({url: 'https://example.com/hook'})
  assert.equal(await onPostReport(post(), bad.deps), 'no-webhook')
  assert.equal(bad.kv.has('alerted:t3_p1'), false)
})

test('a failed send releases the item so a later report can alert again', async () => {
  const f = fakes({responses: [{status: 500}]})
  assert.equal(await onPostReport(post(), f.deps), 'failed')
  assert.equal(f.kv.has('alerted:t3_p1'), false)
  assert.equal(await onPostReport(post(), f.deps), 'sent')
})

test('a rate limit is waited out once, and a long one gives up', async () => {
  const f = fakes({responses: [{status: 429, retryAfterS: 2}, {status: 204}]})
  assert.equal(await onPostReport(post(), f.deps), 'sent')
  assert.deepEqual(f.sleeps, [2000])
  const g = fakes({responses: [{status: 429, retryAfterS: 600}]})
  assert.equal(await onPostReport(post('t3_p2'), g.deps), 'failed')
})

test('a network error releases the item and an empty event is ignored', async () => {
  const f = fakes({responses: [new Error('network'), new Error('network')]})
  assert.equal(await onPostReport(post(), f.deps), 'failed')
  assert.equal(f.kv.has('alerted:t3_p1'), false)
  assert.equal(await onPostReport({reason: 'x'}, f.deps), 'ignored')
})

test('the alert mentions the configured bot so it can read the embed, and nobody else', async () => {
  const f = fakes({botId: '123456789012345678'})
  await onPostReport(post(), f.deps)
  const body = f.sent[0] as {content?: string; allowed_mentions: unknown}
  assert.equal(body.content, '<@123456789012345678>')
  assert.deepEqual(body.allowed_mentions, {users: ['123456789012345678']})
})

test('nothing is sent until Reddit counts enough reports', async () => {
  const current = new Map([['t3_p1', 1]])
  const {deps, sent} = fakes({thresholds: {post: 3, comment: 5}, current})
  assert.equal(await onPostReport(post(), deps), 'below-threshold')
  current.set('t3_p1', 2)
  assert.equal(await onPostReport(post(), deps), 'below-threshold')
  current.set('t3_p1', 3)
  assert.equal(await onPostReport(post(), deps), 'sent')
  assert.equal(await onPostReport(post(), deps), 'duplicate')
  assert.equal(sent.length, 1)
})

test('repeat triggers for the same reports are not counted as new reports', async () => {
  const {deps, sent} = fakes({thresholds: {post: 3, comment: 5}, current: new Map([['t3_p1', 2]])})
  for (let i = 0; i < 4; i++) assert.equal(await onPostReport(post(), deps), 'below-threshold')
  assert.equal(sent.length, 0)
})

test("Reddit's own report count counts toward the threshold", async () => {
  const {deps, sent} = fakes({thresholds: {post: 3, comment: 5}})
  const p = post()
  p.post.numReports = 3
  assert.equal(await onPostReport(p, deps), 'sent')
  const c = comment()
  c.comment.numReports = 4
  assert.equal(await onCommentReport(c, deps), 'below-threshold')
  assert.equal(sent.length, 1)
})

test('report reasons are counted per item, and a first report starts over', async () => {
  const {deps, kv} = fakes({thresholds: {post: 9, comment: 9}})
  const p = post()
  await onPostReport(p, deps)
  p.post.numReports = 2
  await onPostReport(p, deps)
  assert.equal(kv.get('reasons:t3_p1#Spam'), 2)
  p.post.numReports = 1
  await onPostReport(p, deps)
  assert.equal(kv.get('reasons:t3_p1#Spam'), 1)
})

test('route only member mail and keep member names and content out of the webhook',async()=>{
  const {deps,sent}=fakes({url:HOOK,botId:'123456789012345678'})
  const e={conversationType:'sr_user',messageAuthorType:'participant_user',isAutoGenerated:false,
    conversationId:'abc',messageId:'m1',conversationSubreddit:{name:'ExampleSub'},
    subject:'private subject',messageAuthor:{name:'ExampleUser'}}
  for(const [bad,reason] of [[{conversationType:'internal'},'kind'],[{messageAuthorType:'moderator'},'author'],
      [{isAutoGenerated:true},'automatic'],[{conversationSubreddit:{name:'different'}},'community'],
      [{messageId:'bad id'},'format']] as const)
    assert.equal(await onIncomingMail({...e,...bad},'examplesub',deps),'ignored-'+reason)
  assert.equal(sent.length,0)
  assert.equal(await onIncomingMail(e,'examplesub',deps),'sent')
  assert.equal(await onIncomingMail(e,'examplesub',deps),'duplicate')
  assert.equal(await onIncomingMail({...e,messageId:'m2'},'examplesub',deps),'sent')
  assert.equal(sent.length,2)
  assert.doesNotMatch(JSON.stringify(sent),/private subject|ExampleUser/)
  assert.match(JSON.stringify(sent),/rmfd:mail1 examplesub abc m1/)
})

test('a post signal reaches reconciliation below the alert threshold, even without a card',async()=>{
  const {deps}=fakes({thresholds:{post:3,comment:5}})
  const ids:string[]=[]
  const status=await onPostReport(post(),{...deps,indexPost:async id=>{ids.push(id)}})
  assert.deepEqual(ids,['t3_p1'])
  assert.equal(status,'below-threshold')
  assert.equal(await onPostReport(post(),{...deps,indexPost:async()=>{throw Error()}}),'below-threshold')
})

test('an edit to a post that moderators removed wakes the relay without its text', async () => {
  const f = fakes({botId: '123456789012345678', removedBy: 'moderator'})
  const edit = {post: {id: 't3_bow', selftext: 'Unlike other bows, mine has a name.'}, previousBody: 'My bow.'}
  assert.equal(await onPostUpdate(edit, 'examplesub', f.deps), 'sent')
  assert.match(JSON.stringify(f.sent[0]), /rmfd:edit1 examplesub t3_bow/)
  assert.doesNotMatch(JSON.stringify(f.sent[0]), /name/)
  assert.equal(await onPostUpdate({...edit, previousBody: edit.post.selftext}, 'examplesub', f.deps), 'ignored-same')
})

test('edits to other posts are ignored', async () => {
  for (const removedBy of [undefined, 'automod_filtered', 'reddit', 'author', 'deleted']) {
    const f = fakes({botId: '123456789012345678', removedBy})
    assert.equal(await onPostUpdate({post: {id: 'bow', selftext: 'b'}, previousBody: 'a'}, 'examplesub', f.deps), 'ignored-state')
    assert.equal(f.sent.length, 0)
  }
})
