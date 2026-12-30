import {context, reddit as realReddit, redis as realRedis, settings} from '@devvit/web/server'
import {type Reported, buildAlert, isDiscordWebhook} from '../shared/alert.ts'

export type Deps = {
  redis: {
    incrBy(key: string, value: number): Promise<number>
    hIncrBy(key: string, field: string, value: number): Promise<number>
    del(key: string): Promise<unknown>
    expire(key: string, seconds: number): Promise<unknown>
  }
  indexPost?(id:string): Promise<void>
  webhookUrl(): Promise<string | undefined>
  // Reports an item needs before it's sent, the same numbers the Discord bot uses to make a card.
  thresholds(): Promise<{post: number; comment: number}>
  // Reddit's current report count for the item, the number the Discord bot checks.
  currentReports(fullname: string): Promise<number | null>
  // Who took a post down, as Reddit puts it.
  removedBy(fullname: string): Promise<string | undefined>
  botUserId(): Promise<string | undefined>
  userName(userId: string): Promise<string | null>
  send(url: string, body: unknown): Promise<{status: number; retryAfterS?: number}>
  sleep(ms: number): Promise<void>
}

const ALERT_TTL_S = 30 * 24 * 60 * 60
const alertKey = (fullname: string) => `alerted:${fullname}`
export const reasonsKey = (fullname: string) => `reasons:${fullname}`
const asCount = (v: unknown, fallback: number) => {
  const n = Math.floor(Number(v))
  return Number.isFinite(n) && n >= 1 ? n : fallback
}

export const postSignals = 'reported-post-signals-v1'
const realDeps: Deps = {
  async indexPost(id) {
    const now=Date.now()
    await realRedis.zAdd(postSignals,{member:id,score:now})
    await realRedis.zRemRangeByScore(postSignals,0,now-86400000)
    await realRedis.expire(postSignals, 90000)
  },
  redis: realRedis as unknown as Deps['redis'],
  webhookUrl: () => settings.get<string>('discordWebhook'),
  async thresholds() {
    return {
      post: asCount(await settings.get('postReportThreshold'), 3),
      comment: asCount(await settings.get('commentReportThreshold'), 5),
    }
  },
  async currentReports(fullname) {
    try {
      if (fullname.startsWith('t3_')) return (await realReddit.getPostById(fullname as `t3_${string}`)).numberOfReports
      return (await realReddit.getCommentById(fullname as `t1_${string}`)).numReports
    } catch {
      return null
    }
  },
  async removedBy(fullname) {
    try {
      return (await realReddit.getPostById(fullname as `t3_${string}`)).removedByCategory
    } catch {
      return undefined
    }
  },
  botUserId: () => settings.get<string>('discordBotUserId'),
  async userName(userId) {
    try {
      return (await realReddit.getUserById(userId as `t2_${string}`))?.username ?? null
    } catch {
      return null
    }
  },
  async send(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      headers: {'content-type': 'application/json'},
      body: JSON.stringify(body),
    })
    let retryAfterS: number | undefined
    if (res.status === 429) {
      const data = (await res.json().catch(() => ({}))) as {retry_after?: number}
      retryAfterS = data.retry_after
    }
    return {status: res.status, retryAfterS}
  },
  sleep: ms => new Promise(r => setTimeout(r, ms)),
}

// One alert per reported item. Returns what happened, for the log.
export async function alertOnce(r: Reported, deps: Deps = realDeps): Promise<'sent' | 'duplicate' | 'no-webhook' | 'failed' | 'below-threshold'> {
  // Reddit gives apps each report reason but not how many times it was used, so the app counts
  // them. A first report starts a new count (approving an item clears its reports).
  if (r.kind==='post' && deps.indexPost) {
    try {await deps.indexPost(r.fullname)} catch {console.warn('Post signal unavailable')}
  }
  const reasons = reasonsKey(r.fullname)
  if ((r.totalReports || 0) <= 1) await deps.redis.del(reasons)
  if (r.reportReason) await deps.redis.hIncrBy(reasons, r.reportReason, 1)
  await deps.redis.expire(reasons, ALERT_TTL_S)

  const url = await deps.webhookUrl()
  if (!url || !isDiscordWebhook(url)) return 'no-webhook'

  // Below the threshold the Discord bot makes no card, so nothing is sent. The count is Reddit's,
  // the same one the bot checks: counting trigger events overcounts repeat reports, and a message
  // sent too early sits in Discord without buttons until the bot removes it. If Reddit's count
  // lags, the bot's own poll makes the card a minute or two later.
  const reports = Math.max(r.totalReports || 0, (await deps.currentReports(r.fullname)) ?? 0)
  const t = await deps.thresholds()
  if (reports < (r.kind === 'post' ? t.post : t.comment)) return 'below-threshold'
  r = {...r, totalReports: reports}

  // incrBy is atomic: whoever gets 1 owns this item's alert. The key is released if sending fails.
  const key = alertKey(r.fullname)
  if ((await deps.redis.incrBy(key, 1)) !== 1) return 'duplicate'
  await deps.redis.expire(key, ALERT_TTL_S)

  const body = buildAlert({...r, author: r.author}, await deps.botUserId())
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const res = await deps.send(url, body)
      if (res.status >= 200 && res.status < 300) return 'sent'
      if (res.status === 429 && res.retryAfterS !== undefined && res.retryAfterS <= 10) {
        await deps.sleep(res.retryAfterS * 1000)
        continue
      }
      break
    } catch {
      // fall through to release the key
    }
  }
  await deps.redis.del(key)
  return 'failed'
}

type PostEvent = {
  post?: {id: string; title: string; selftext: string; authorId: string; numReports: number; createdAt: number; permalink: string}
  subreddit?: {name: string}
  reason: string
}
type CommentEvent = {
  comment?: {id: string; body: string; author: string; numReports: number; createdAt: number; permalink: string}
  subreddit?: {name: string}
  reason: string
}

export async function onPostReport(event: PostEvent, deps: Deps = realDeps) {
  const p = event.post
  if (!p) return 'ignored'
  return alertOnce(
    {
      fullname: p.id.startsWith('t3_') ? p.id : `t3_${p.id}`,
      kind: 'post',
      subreddit: event.subreddit?.name ?? context.subredditName,
      author: await deps.userName(p.authorId),
      permalink: p.permalink,
      title: p.title,
      text: p.selftext,
      reportReason: event.reason,
      totalReports: p.numReports,
      createdAtMs: p.createdAt,
    },
    deps,
  )
}

export async function onCommentReport(event: CommentEvent, deps: Deps = realDeps) {
  const c = event.comment
  if (!c) return 'ignored'
  const author = c.author.startsWith('t2_') ? await deps.userName(c.author) : c.author
  return alertOnce(
    {
      fullname: c.id.startsWith('t1_') ? c.id : `t1_${c.id}`,
      kind: 'comment',
      subreddit: event.subreddit?.name ?? context.subredditName,
      author,
      permalink: c.permalink,
      title: null,
      text: c.body,
      reportReason: event.reason,
      totalReports: c.numReports,
      createdAtMs: c.createdAt,
    },
    deps,
  )
}

// Tells the relay that something happened, without any of the text. The relay deduplicates, including a timeout after a
// successful send.
async function wake(url: string, bot: string, title: string, marker: string[], deps: Deps) {
  const body = {
    content: '<@' + bot + '>', flags: 4096, allowed_mentions:{users:[bot]},
    embeds:[{title,footer:{text:marker.join(' ')}}],
  }
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const response = await deps.send(url, body)
      if (response.status >= 200 && response.status < 300) return true
      if (response.status === 429 && (response.retryAfterS ?? 20) <= 10)
        await deps.sleep(response.retryAfterS! * 1000)
      else if (response.status < 500) break
    } catch {
      // try once more
    }
  }
  return false
}

// An author who fixes a post that we removed shouldn't have to wait for somebody to look again. Edits to posts that are up,
// held or deleted don't matter here.
export async function onPostUpdate(event: {post?: {id: string; selftext?: string}; previousBody?: string}, sub: string, deps: Deps = realDeps) {
  const id = event.post?.id && (event.post.id.startsWith('t3_') ? event.post.id : 't3_' + event.post.id)
  if (!id || !/^t3_[a-z0-9]{1,16}$/.test(id)) return 'ignored-format'
  if (event.previousBody !== undefined && event.previousBody === event.post!.selftext) return 'ignored-same'
  if (await deps.removedBy(id) !== 'moderator') return 'ignored-state'
  const [url, bot] = await Promise.all([deps.webhookUrl(), deps.botUserId()])
  if (!url || !isDiscordWebhook(url) || !bot || !/^\d{15,25}$/.test(bot)) return 'no-route'
  return await wake(url, bot, 'Edited post', ['rmfd:edit1', sub, id], deps) ? 'sent' : 'failed'
}

// A wakeup for the relay, never a copy of the mail. Only member messages
// should make a new card. Internal notes and our own replies can't trigger it.
type MailEvent = {
  conversationType?: string; messageAuthorType?: string; isAutoGenerated?: boolean
  conversationSubreddit?: {name?: string}; conversationId?: string; messageId?: string
}
export async function onIncomingMail(event: MailEvent, sub: string, deps: Deps = realDeps) {
  const {conversationId: id, messageId: msg} = event
  // Log only a fixed category. Never include message IDs or event fields.
  if (event.conversationType !== 'sr_user') return 'ignored-kind'
  if (event.messageAuthorType !== 'participant_user') return 'ignored-author'
  if (event.isAutoGenerated) return 'ignored-automatic'
  if (!sub || event.conversationSubreddit?.name?.toLowerCase() !== sub.toLowerCase()) return 'ignored-community'
  if (!id || !msg || !/^[a-z0-9]{1,32}$/i.test(id) || !/^[a-z0-9]{1,32}$/i.test(msg)) return 'ignored-format'
  const [url, bot] = await Promise.all([deps.webhookUrl(), deps.botUserId()])
  if (!url || !isDiscordWebhook(url) || !bot || !/^\d{15,25}$/.test(bot)) return 'no-route'
  const key = 'mail-event:' + id + ':' + msg
  if ((await deps.redis.incrBy(key,1)) !== 1) return 'duplicate'
  await deps.redis.expire(key, ALERT_TTL_S)
  if (await wake(url, bot, 'Incoming modmail', ['rmfd:mail1',sub,id,msg], deps)) return 'sent'
  await deps.redis.del(key)
  return 'failed'
}
