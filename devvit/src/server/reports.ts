import {context, reddit as realReddit, redis as realRedis, settings} from '@devvit/web/server'
import {type Reported, buildAlert, isDiscordWebhook} from '../shared/alert.ts'

export type Deps = {
  redis: {
    incrBy(key: string, value: number): Promise<number>
    hIncrBy(key: string, field: string, value: number): Promise<number>
    del(key: string): Promise<unknown>
    expire(key: string, seconds: number): Promise<unknown>
    zAdd(key: string, member: {member: string; score: number}): Promise<unknown>
  }
  webhookUrl(): Promise<string | undefined>
  // Reports an item needs before it's sent, the same numbers the Discord bot uses to make a card.
  thresholds(): Promise<{post: number; comment: number}>
  // Reddit's current report count for the item, the number the Discord bot checks.
  currentReports(fullname: string): Promise<number | null>
  // Whether a moderator, or a filter holding the item, stands behind a report that asks for a person.
  asksForPerson(fullname: string, reason: string): Promise<boolean>
  botUserId(): Promise<string | undefined>
  userName(userId: string): Promise<string | null>
  send(url: string, body: unknown): Promise<{status: number; retryAfterS?: number}>
  sleep(ms: number): Promise<void>
}

// A moderator or another app starts a report with this to get a card without waiting for more reports.
export const NEEDS_PERSON_PREFIX = 'Needs a person:'
// What removedByCategory says while a filter holds an item and nobody has decided on it.
export const HELD = new Set(['automod_filtered', 'reddit'])
// Items that asked for a person, by when. Reddit leaves a held post out of its report listing, so
// the bot gets these from here until it has had plenty of time to make a card.
const NEEDS_PERSON_KEY = 'needs-person'
const NEEDS_PERSON_LISTED_MS = 60 * 60 * 1000
export async function recentNeedsPerson(redis: {
  zRange(key: string, start: number, stop: number, o: {by: 'score'}): Promise<Array<{member: string}>>
}): Promise<string[]> {
  const now = Date.now()
  return (await redis.zRange(NEEDS_PERSON_KEY, now - NEEDS_PERSON_LISTED_MS, now, {by: 'score'})).map(x => x.member)
}

const ALERT_TTL_S = 30 * 24 * 60 * 60
const alertKey = (fullname: string) => `alerted:${fullname}`
export const reasonsKey = (fullname: string) => `reasons:${fullname}`
const asCount = (v: unknown, fallback: number) => {
  const n = Math.floor(Number(v))
  return Number.isFinite(n) && n >= 1 ? n : fallback
}

const realDeps: Deps = {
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
  async asksForPerson(fullname, reason) {
    try {
      if (fullname.startsWith('t1_')) return (await realReddit.getCommentById(fullname as `t1_${string}`)).modReportReasons.includes(reason)
      const post = await realReddit.getPostById(fullname as `t3_${string}`)
      // Reddit files reports on a held post as already dismissed, so they can't be read back. Players
      // can't see the post to report it.
      return post.modReportReasons.includes(reason) || HELD.has(post.removedByCategory ?? '')
    } catch {
      return false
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
  const reasons = reasonsKey(r.fullname)
  if ((r.totalReports || 0) <= 1) await deps.redis.del(reasons)
  if (r.reportReason) await deps.redis.hIncrBy(reasons, r.reportReason, 1)
  await deps.redis.expire(reasons, ALERT_TTL_S)

  const needsPerson = r.reportReason.startsWith(NEEDS_PERSON_PREFIX) && (await deps.asksForPerson(r.fullname, r.reportReason))
  if (needsPerson) {
    await deps.redis.zAdd(NEEDS_PERSON_KEY, {member: r.fullname, score: Date.now()})
    await deps.redis.expire(NEEDS_PERSON_KEY, ALERT_TTL_S)
  }

  const url = await deps.webhookUrl()
  if (!url || !isDiscordWebhook(url)) return 'no-webhook'

  // Below the threshold the Discord bot makes no card, so nothing is sent. The count is Reddit's,
  // the same one the bot checks: counting trigger events overcounts repeat reports, and a message
  // sent too early sits in Discord without buttons until the bot removes it. If Reddit's count
  // lags, the bot's own poll makes the card a minute or two later.
  const reports = Math.max(r.totalReports || 0, (await deps.currentReports(r.fullname)) ?? 0)
  const t = await deps.thresholds()
  if (!needsPerson && reports < (r.kind === 'post' ? t.post : t.comment)) return 'below-threshold'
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
