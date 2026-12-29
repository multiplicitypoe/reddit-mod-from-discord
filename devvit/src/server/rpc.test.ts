import assert from 'node:assert/strict'
import {test} from 'node:test'
import {type CommentLike, handleRpc, rawPost, type PostLike, type RedditLike, RpcError} from './rpc.ts'

const mods = [
  {username: 'Erin_Example', moderatorInfo: {modPermissions: ['all']}},
  {username: 'Frank_Example', moderatorInfo: {modPermissions: ['wiki']}},
]

function fakes() {
  const calls: string[] = []
  const rec = (name: string) => async (...args: unknown[]) => void calls.push(`${name}${args.length ? ' ' + JSON.stringify(args) : ''}`)
  const post = (id: string, sub = 'examplesub'): PostLike => ({
    id, subredditName: sub, authorName: 'Carol_Example', permalink: `/r/${sub}/comments/${id.slice(3)}/a/`,
    title: 'Nobody gave Carol a color', body: 'see title', url: `https://www.reddit.com/r/${sub}/comments/${id.slice(3)}/a/`,
    thumbnail: undefined, createdAt: new Date(1_000_000), numberOfComments: 4, numberOfReports: 3,
    userReportReasons: ['Spam', 'Rule 1'], modReports: [{reason: 'look', author: 'somemod'}],
    locked: false, ignoringReports: false, removed: false, spam: false, approved: false,
    approve: rec(`approve ${id}`), remove: rec(`remove ${id}`), lock: rec(`lock ${id}`), unlock: rec(`unlock ${id}`),
    ignoreReports: rec(`ignore ${id}`), unignoreReports: rec(`unignore ${id}`), addRemovalNote: rec(`note ${id}`),
  })
  const comment = (id: string, parentId = 't3_p1'): CommentLike => ({
    id, subredditName: 'examplesub', authorName: 'Dave_Example', permalink: `/r/examplesub/comments/p1/a/${id.slice(3)}/`,
    body: 'hello', createdAt: new Date(2_000_000), numReports: 5, userReportReasons: ['Rude'], modReports: [],
    parentId, postId: 't3_p1', locked: false, ignoringReports: false, removed: false, spam: false, approved: false,
    approve: rec(`approve ${id}`), remove: rec(`remove ${id}`), lock: rec(`lock ${id}`), unlock: rec(`unlock ${id}`),
    ignoreReports: rec(`ignore ${id}`), unignoreReports: rec(`unignore ${id}`), addRemovalNote: rec(`note ${id}`),
    distinguish: rec(`distinguish ${id}`),
  })
  const posts: Record<string, PostLike> = {t3_p1: post('t3_p1'), t3_other: post('t3_other', 'othersub')}
  const comments: Record<string, CommentLike> = {t1_c1: comment('t1_c1'), t1_c2: comment('t1_c2', 't1_c1')}
  let wikiExists = false
  const reddit: RedditLike = {
    getPostById: async id => posts[id] ?? Promise.reject(new Error('not found')),
    getCommentById: async id => comments[id] ?? Promise.reject(new Error('not found')),
    getReports: () => ({get: async () => [posts.t3_p1!, comments.t1_c2!]}),
    submitComment: async o => { calls.push(`comment ${o.id} ${o.text}`); return comment('t1_new', o.id) },
    banUser: async o => void calls.push(`ban ${JSON.stringify(o)}`),
    modMail: {createConversation: async o => { calls.push(`modmail ${o.to}`); return {conversation: {id: 'abc12'}} }},
    getWikiPage: async (_s, page) => (page === 'toolbox' ? {content: '{"removalReasons":{}}'} : Promise.reject(new Error('nope'))),
    updateWikiPage: async o => (o.page === 'feedback_request' && !wikiExists ? Promise.reject(new Error('nope')) : void calls.push(`edit ${o.page} ${o.content}`)),
    createWikiPage: async o => { wikiExists = true; calls.push(`create ${o.page} ${o.content}`) },
    updateWikiPageSettings: async o => void calls.push(`settings ${o.page} ${o.listed} ${o.permLevel}`),
    getRules: async () => [{shortName: 'Be nice', description: 'Please'}],
    getModerationLog: () => ({get: async () => [{type: 'removelink', moderatorName: 'somemod', createdAt: new Date(3_000_000), details: 'remove', target: {id: 't3_p1'}}]}),
    getAppUser: async () => ({username: 'example-modqueue'}),
    getModerators: o => ({get: async () => mods.filter(m => !o.username || m.username.toLowerCase() === o.username.toLowerCase())}),
  }
  const raw = (op: string, args: Record<string, unknown> = {}) => handleRpc({op, args}, reddit, 'examplesub')
  const rpc = (op: string, args: Record<string, unknown> = {}) => raw(op, {actingMod: 'Erin_Example', ...args})
  return {rpc, raw, calls, posts, reddit, comments}
}

test('reports come back in Reddit JSON field names, with the post title on comments', async () => {
  const {rpc} = fakes()
  const {items} = (await rpc('reports', {limit: 50})) as {items: Array<Record<string, unknown>>}
  assert.equal(items.length, 2)
  assert.equal(items[0]!.name, 't3_p1')
  assert.equal(items[0]!.kind, 'submission')
  assert.equal(items[0]!.num_reports, 3)
  assert.deepEqual(items[0]!.mod_reports, [['look', 'somemod']])
  assert.equal(items[1]!.kind, 'comment')
  assert.equal(items[1]!.title, 'Nobody gave Carol a color')
  assert.equal(items[1]!.parent_id, 't1_c1')
})

test('moderation actions reach the item', async () => {
  const {rpc, calls} = fakes()
  await rpc('approve', {id: 't3_p1'})
  await rpc('remove', {id: 't1_c1', spam: false, modNote: 'rule 2'})
  await rpc('lock', {id: 't3_p1', locked: true})
  await rpc('ignoreReports', {id: 't3_p1', ignored: false})
  assert.ok(calls.includes('approve t3_p1'))
  assert.ok(calls.some(c => c.startsWith('remove t1_c1')))
  assert.ok(calls.some(c => c.startsWith('note t1_c1') && c.includes('rule 2 (u/Erin_Example)')))
  assert.ok(calls.includes('lock t3_p1'))
  assert.ok(calls.includes('unignore t3_p1'))
})

test('nothing outside the install subreddit can be touched', async () => {
  const {rpc, calls} = fakes()
  await assert.rejects(rpc('approve', {id: 't3_other'}), (e: RpcError) => e.status === 403)
  await assert.rejects(rpc('ban', {subreddit: 'othersub', username: 'x'}), (e: RpcError) => e.status === 403)
  assert.equal(calls.length, 0)
})

test('an action runs only for a mod of the subreddit with the right permission', async () => {
  const {raw, calls} = fakes()
  await assert.rejects(raw('approve', {id: 't3_p1'}), (e: RpcError) => e.status === 403)
  await assert.rejects(raw('approve', {id: 't3_p1', actingMod: 'Dave_Example'}), (e: RpcError) => e.status === 403 && /isn't a moderator/.test(e.message))
  await assert.rejects(raw('remove', {id: 't3_p1', spam: false, actingMod: 'Frank_Example'}), (e: RpcError) => e.status === 403 && /posts permission/.test(e.message))
  assert.equal(calls.length, 0)
  await raw('approve', {id: 't3_p1', actingMod: 'u/erin_example'})
  assert.deepEqual(await raw('state', {id: 't3_p1'}).then(() => 'read ok'), 'read ok')
  assert.deepEqual(calls, ['approve t3_p1'])
})

test('a missing item is a 404', async () => {
  const {rpc} = fakes()
  await assert.rejects(rpc('approve', {id: 't3_gone'}), (e: RpcError) => e.status === 404)
})

test('bad requests are refused without acting', async () => {
  const {rpc, calls} = fakes()
  await assert.rejects(rpc('approve', {id: 'u_spez'}), (e: RpcError) => e.status === 400)
  await assert.rejects(rpc('teleport'), (e: RpcError) => e.status === 400)
  await assert.rejects(handleRpc('nope', {} as RedditLike, 'examplesub'), (e: RpcError) => e.status === 400)
  assert.equal(calls.length, 0)
})

test('a reply is posted and distinguished, and can lock the post', async () => {
  const {rpc, calls} = fakes()
  const out = (await rpc('reply', {id: 't3_p1', body: 'Removed, see rule 1', sticky: true, lock: true})) as {permalink: string}
  assert.ok(out.permalink.includes('new'))
  assert.ok(calls.includes('comment t3_p1 Removed, see rule 1'))
  assert.ok(calls.some(c => c.startsWith('distinguish t1_new')))
  assert.ok(calls.includes('lock t3_p1'))
})

test('ban, modmail, wiki, rules and modlog work in the own subreddit', async () => {
  const {rpc, calls} = fakes()
  await rpc('ban', {subreddit: 'ExampleSub', username: 'Dave_Example', durationDays: 3, reason: 'Rule 1', note: '', message: 'bye'})
  assert.ok(calls.some(c => c.startsWith('ban') && c.includes('"duration":3') && c.includes('"note":"u/Erin_Example"')))
  assert.deepEqual(await rpc('modmail', {subreddit: 'examplesub', recipient: 'Dave_Example', subject: 's', body: 'b', authorHidden: true}), {conversationId: 'abc12'})
  assert.deepEqual(await rpc('wiki', {subreddit: 'examplesub', page: 'missing'}), {content: null})
  assert.deepEqual(await rpc('rules', {subreddit: 'examplesub'}), {rules: [{short_name: 'Be nice', description: 'Please'}]})
  const {entries} = (await rpc('modlog', {subreddit: 'examplesub', limit: 10})) as {entries: Array<Record<string, unknown>>}
  assert.equal(entries[0]!.target_fullname, 't3_p1')
  assert.equal(entries[0]!.mod, 'somemod')
})

test('comment extras give the parent comment and the post', async () => {
  const {rpc} = fakes()
  const out = (await rpc('commentExtras', {id: 't1_c2'})) as {parent?: {author: string}; post?: {name: string}}
  assert.equal(out.parent?.author, 'Dave_Example')
  assert.equal(out.post?.name, 't3_p1')
})

test('report reason counts are used only when they match the total', async () => {
  const {withCounts} = await import('./rpc.ts')
  assert.deepEqual(withCounts(['Spam', 'Rule 1'], 3, {Spam: '2', 'Rule 1': '1'}), [['Spam', 2], ['Rule 1', 1]])
  assert.deepEqual(withCounts(['A','B'],3,{A:'2',C:'1'}),['A','B'])
  assert.deepEqual(withCounts(['A','B'],3,{A:'1.5',B:'1.5'}),['A','B'])
  assert.deepEqual(withCounts(['Spam'], 1, {Spam: '4'}), ['Spam'])
})

test('post filters retain their category in reports and state', async () => {
  const {rpc, posts} = fakes()
  posts.t3_p1!.removedByCategory = 'automod_filtered'
  const {items} = await rpc('reports') as {items: Array<Record<string, unknown>>}
  const {item} = await rpc('state', {id: 't3_p1'}) as {item: Record<string, unknown>}
  assert.equal(items[0]!.removed_by_category, 'automod_filtered')
  assert.equal(item.removed_by_category, 'automod_filtered')
})

test('a feedback request goes on a mod-only page, for mods who can edit the wiki', async () => {
  const {rpc, raw, calls} = fakes()
  await rpc('feedbackRequest', {id: 'r1', action: 'preview', actingMod: 'Frank_Example'})
  await rpc('feedbackRequest', {id: 'r2', action: 'publish', draftedAt: '2026-01-01T00:00:00.000Z'})
  assert.deepEqual(calls, [
    'create feedback_request {"id":"r1","action":"preview"}', 'settings feedback_request false 2',
    'edit feedback_request {"id":"r2","action":"publish","draftedAt":"2026-01-01T00:00:00.000Z"}', 'settings feedback_request false 2',
  ])
  await assert.rejects(rpc('feedbackRequest', {id: 'r3', action: 'delete'}), (e: RpcError) => e.status === 400)
  await assert.rejects(raw('feedbackRequest', {id: 'r4', action: 'draft', actingMod: 'Carol_Example'}), (e: RpcError) => e.status === 403)
})

test('crossposts retain their parent without reading another community',async()=>{
  const {rpc,posts}=fakes()
  posts.t3_p1!.crosspostParentId='t3_parent'
  const {item}=await rpc('state',{id:'t3_p1'}) as {item:{parent_id:string}}
  assert.equal(item.parent_id,'t3_parent')
})

test('post review includes the visible flair only when available', () => {
  const p = fakes().posts.t3_p1!
  assert.equal('link_flair_text' in rawPost(p), false)
  assert.equal(rawPost({...p, flair:{text:'Guide'}}).link_flair_text, 'Guide')
})

test('crosspost evidence only exposes public parent text through a local post', async () => {
  const {raw, posts, reddit, calls} = fakes()
  const p = posts.t3_other!
  const read = () => raw('crosspostContext', {id: 't3_p1', parent: p.id})
  assert.deepEqual(await read(), {})
  posts.t3_p1!.crosspostParentId = p.id
  p.nsfw = false
  reddit.getSubredditByName = async name => ({name, type: 'private', nsfw: false})
  assert.deepEqual(await read(), {})
  reddit.getSubredditByName = async name => ({name, type: 'public', nsfw: false})
  assert.deepEqual(await read(), {source: {id: p.id, community: p.subredditName, title: p.title, body: p.body, media: false}})
  await assert.rejects(raw('crosspostContext', {id: p.id}), (e: RpcError) => e.status === 403)
  await assert.rejects(raw('state', {id: p.id}), (e: RpcError) => e.status === 403)
  for (const change of [{removed:true}, {nsfw:true}, {authorName:'[deleted]'}, {crosspostParentId:'t3_next'}, {quarantined:true}]) {
    posts.t3_other = {...p, ...change}
    assert.deepEqual(await read(), {})
  }
  assert.deepEqual(calls, [])
})

test('participation is bounded, local and excludes the author’s own and later threads', async () => {
  const {raw, reddit, posts, comments} = fakes()
  const p = posts.t3_p1!
  const read = () => raw('participation', {id:p.id, username:'Someone_Else'})
  assert.deepEqual(await read(), {})
  reddit.getPostsByUser = args => {
    assert.equal(args.username, p.authorName)
    return {get: async () => [{...p, id:'t3_own', createdAt:new Date(1)}, posts.t3_other!]}
  }
  const c = {...comments.t1_c1!, authorName:p.authorName, postId:'t3_discussion', createdAt:new Date(2)}
  reddit.getCommentsByUser = () => ({get:async () => [c, c, {...c, postId:'t3_own'},
    {...c, postId:'t3_later', createdAt:new Date(3000000)}, {...c, postId:'t3_other', subredditName:'othersub'}]})
  assert.deepEqual(await read(), {sample:{other_threads_in_sample:1, earlier_posts_in_week:1, limited:false}})
  await assert.rejects(raw('participation', {id:'t3_other'}), (e: RpcError) => e.status === 403)
})

test('recent posts leave out anything removed or from another community', async () => {
  const {rpc, posts, reddit} = fakes()
  const p = posts.t3_p1!
  reddit.getNewPosts = () => ({get: async () => [
    {...p, id: 't3_up', removed: false, spam: false, flair: {text: 'Tool'}}, {...p, id: 't3_gone', removed: true},
    {...p, id: 't3_held', removedByCategory: 'automod_filtered'}, {...p, id: 't3_far', subredditName: 'elsewhere'},
  ]})
  const {items} = await rpc('recentPosts') as {items: {id: string, flair: string}[]}
  assert.deepEqual(items.map(x => [x.id, x.flair]), [['t3_up', 'Tool']])
})

test("an author's comments come only from their own post", async () => {
  const {rpc, comments, reddit} = fakes()
  const c = comments.t1_c1!
  reddit.getCommentsByUser = args => {
    assert.equal(args.username, 'Carol_Example')
    return {get: async () => [{...c, body: 'I drew every bow by hand.'}, {...c, body: 'gone', removed: true},
      {...c, body: 'elsewhere', postId: 't3_far'}]}
  }
  assert.deepEqual(await rpc('authorComments', {id: 't3_p1'}), {items: ['I drew every bow by hand.']})
  await assert.rejects(rpc('authorComments', {id: 't3_other'}), (e: RpcError) => e.status === 403)
})
