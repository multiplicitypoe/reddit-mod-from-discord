import {repostRisk} from './repostRisk.ts'
import {mailAction, MailError, type MailAPI, type Claim} from './mail.ts'
// Moderation calls from the Discord bot. The bot posts {op, args} to the app's external endpoint
// with a managed token (Reddit checks the token before the request gets here), and the app acts
// as its own account in the subreddit it's installed in. Every action names the Reddit mod who
// asked for it, and runs only if that account moderates the subreddit with the needed permission. Items come back in the field names of
// Reddit's JSON, so the bot can read them the same way it reads Data API results.

export type RawItem = {
  name: string
  kind: 'comment' | 'submission'
  subreddit: string
  author: string
  permalink: string
  title: string
  body: string
  url: string | null
  thumbnail: string | null
  gallery_urls?: string[]
  nsfw?: boolean
  link_flair_text?: string
  is_self: boolean | null
  num_comments: number | null
  num_reports: number
  score?: number
  user_reports: Array<string | [string, number]>
  mod_reports: Array<[string, string]>
  created_utc: number
  locked: boolean
  ignore_reports: boolean
  removed: boolean
  approved: boolean
  removed_by_category?: string
  parent_id: string | null
}

type Report = {reason: string; author: string}
export type PostLike = {
  archived?:boolean; nsfw?:boolean; quarantined?:boolean; edited?:boolean
  flair?: {text?: string | undefined} | undefined
  crosspostParentId?: string | undefined
  id: string; subredditName: string; authorName: string; permalink: string; title: string
  body?: string | undefined; url: string; thumbnail?: {url: string} | undefined; createdAt: Date
  numberOfComments: number; numberOfReports: number; userReportReasons: string[]; modReports: Report[]
  locked: boolean; ignoringReports: boolean; removed: boolean; spam: boolean; approved: boolean
  gallery?: Array<{url: string}>
  removedByCategory?: string | undefined
  approve(): Promise<void>; remove(isSpam?: boolean): Promise<void>; lock(): Promise<void>; unlock(): Promise<void>
  ignoreReports(): Promise<void>; unignoreReports(): Promise<void>
  addRemovalNote(o: {reasonId: string; modNote?: string}): Promise<void>
}
export type CommentLike = {
  bannedAtUtc?: number
  edited?: boolean
  id: string; subredditName: string; authorName: string; permalink: string; body: string; createdAt: Date
  numReports: number; userReportReasons: string[]; modReports: Report[]; parentId: string; postId: string
  locked: boolean; ignoringReports: boolean; removed: boolean; spam: boolean; approved: boolean
  approve(): Promise<void>; remove(isSpam?: boolean): Promise<void>; lock(): Promise<void>; unlock(): Promise<void>
  ignoreReports(): Promise<void>; unignoreReports(): Promise<void>; distinguish(sticky?: boolean): Promise<void>
  addRemovalNote(o: {reasonId: string; modNote?: string}): Promise<void>
}
type ListingLike<T> = {get(count: number): Promise<T[]>}
export type RedditLike = {
  getSubredditByName?(name: string): Promise<{name: string; type: string; nsfw: boolean}>
  getCommentsByUser?(args:{username:string;sort:'new';limit:number;pageSize:number}): ListingLike<CommentLike>
  getPostsByUser?(args:{username:string;sort:'new';limit:number;pageSize:number}): ListingLike<PostLike>
  getNewPosts?(o: {subredditName: string; limit: number; pageSize: number}): ListingLike<PostLike>
  getPostById(id: `t3_${string}`): Promise<PostLike>
  getCommentById(id: `t1_${string}`): Promise<CommentLike>
  getReports(o: {type: 'all'; subreddit: string; limit?: number}): ListingLike<PostLike | CommentLike>
  submitComment(o: {id: `t1_${string}` | `t3_${string}`; text: string; runAs?: 'APP'}): Promise<CommentLike>
  getBannedUsers(o:{subredditName:string;username:string;limit:number}): ListingLike<{username:string;date:Date;note?:string}>
  unbanUser(username:string, subredditName:string): Promise<void>
  addModNote(o:{subreddit:string;user:string;note:string}): Promise<{id:string}>
  banUser(o: {subredditName: string; username: string; duration?: number; reason?: string; note?: string; message?: string}): Promise<void>
  modMail: MailAPI & {createConversation(o: {subredditName: string; subject: string; body: string; to?: string | null; isAuthorHidden?: boolean}): Promise<{conversation: {id?: string | undefined}}>}
  getWikiPage(subreddit: string, page: string): Promise<{content: string}>
  updateWikiPage(o: {subredditName: string; page: string; content: string; reason?: string}): Promise<unknown>
  createWikiPage(o: {subredditName: string; page: string; content: string; reason?: string}): Promise<unknown>
  updateWikiPageSettings(o: {subredditName: string; page: string; listed: boolean; permLevel: number}): Promise<unknown>
  getRules(subreddit: string): Promise<Array<{shortName: string; description: string}>>
  getModerationLog(o: {subredditName: string; type?:'banuser'|'unbanuser'; limit?: number; pageSize?: number}): ListingLike<{
    type: string; moderatorName: string; createdAt: Date; details?: string | undefined; target?: {id: string; author?:string | undefined} | undefined
  }>
  getAppUser(): Promise<{username: string} | undefined>
  getModerators(o: {subredditName: string; username?: string}): ListingLike<{username: string; moderatorInfo?: {modPermissions: string[]}}>
}

// Counts the app kept from report triggers, by reason (see reports.ts).
export type ReasonCounts = (fullname: string) => Promise<Record<string, string>>

// Reddit gives an app the reasons but not their counts. The app's own counts are used when they
// add up to Reddit's total, which also means they are from the current round of reports.
export function withCounts(reasons: string[], total: number, counts: Record<string, string>): Array<string | [string, number]> {
  const distinct = [...new Set(reasons)]
  if (!distinct.length || distinct.length !== reasons.length || Object.keys(counts).length!==distinct.length)
    return reasons
  const nums = distinct.map(r => Number(counts[r]))
  if (!nums.every(n => Number.isSafeInteger(n) && n > 0) || nums.reduce((a,b)=>a+b,0)!==total)
    return reasons
  return distinct.map((r,i)=>[r,nums[i]!])
}

export class RpcError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

const isPost = (x: PostLike | CommentLike): x is PostLike => x.id.startsWith('t3_')
const str = (v: unknown, name: string): string => {
  if (typeof v !== 'string') throw new RpcError(400, `${name} must be a string`)
  return v
}
const bool = (v: unknown, name: string): boolean => {
  if (typeof v !== 'boolean') throw new RpcError(400, `${name} must be true or false`)
  return v
}
function thingId(v: unknown): `t1_${string}` | `t3_${string}` {
  const id = str(v, 'id')
  if (!/^t[13]_[a-z0-9]+$/.test(id)) throw new RpcError(400, `not a post or comment id: ${id}`)
  return id as `t1_${string}` | `t3_${string}`
}
const secs = (d: Date) => d.getTime() / 1000

// The Reddit mod permission each action needs.
const NEEDS: Record<string, string> = {
  approve: 'posts', remove: 'posts', lock: 'posts', ignoreReports: 'posts', reply: 'posts', ban: 'access', modmail: 'mail',
  feedbackRequest: 'wiki', mailFollowup: 'mail', mailReopen: 'mail', mailNote: 'mail', mailList: 'mail', mailOpen: 'mail', mailReply: 'mail', mailResolve: 'mail', mailUnban: 'mail', repostRisk: 'posts',
}

// Where the app that keeps the feedback megathread looks for requests. It answers on
// feedback_request_status, which the bot reads with the wiki op.
const FEEDBACK_REQUEST_PAGE = 'feedback_request'
const MODS_ONLY = 2

async function actingMod(reddit: RedditLike, subreddit: string, op: string, v: unknown): Promise<string> {
  const need = NEEDS[op]!
  const name = (typeof v === 'string' ? v : '').trim().replace(/^\/?u\//i, '')
  if (!/^[A-Za-z0-9_-]{3,20}$/.test(name)) throw new RpcError(403, 'actions need the Reddit mod who asked for them')
  let mods: Array<{username: string; moderatorInfo?: {modPermissions: string[]}}>
  try {
    mods = await reddit.getModerators({subredditName: subreddit, username: name}).get(5)
  } catch {
    throw new RpcError(503, `couldn't check the mod list of r/${subreddit}`)
  }
  const mod = mods.find(m => m.username.toLowerCase() === name.toLowerCase())
  if (!mod) throw new RpcError(403, `u/${name} isn't a moderator of r/${subreddit}`)
  const perms = mod.moderatorInfo?.modPermissions ?? []
  if (!perms.includes('all') && !perms.includes(need))
    throw new RpcError(403, `u/${name} doesn't have the ${need} permission in r/${subreddit}`)
  return mod.username
}

export function rawPost(p: PostLike): RawItem {
  const isSelf = !p.url || p.url.includes(p.permalink)
  const thumb = p.thumbnail?.url
  return {
    name: p.id, kind: 'submission', subreddit: p.subredditName, author: p.authorName || '[deleted]',
    permalink: p.permalink, title: p.title, body: p.body ?? '',
    url: isSelf ? null : p.url, thumbnail: thumb && /^https?:/.test(thumb) ? thumb : (p.gallery?.[0]?.url ?? null),
    ...(p.gallery?.length ? {gallery_urls:p.gallery.map(g=>g.url)} : {}),
    ...(typeof p.nsfw==='boolean'? {nsfw:p.nsfw}:{}),
    ...(p.flair?.text ? {link_flair_text:p.flair.text} : {}),
    is_self: isSelf, ...('score' in p && typeof p.score === 'number' ? {score:p.score} : {}), num_comments: p.numberOfComments, num_reports: p.numberOfReports,
    user_reports: p.userReportReasons, mod_reports: p.modReports.map(r => [r.reason, r.author]),
    created_utc: secs(p.createdAt), locked: p.locked, ignore_reports: p.ignoringReports,
    removed: p.removed || p.spam, approved: p.approved, parent_id: p.crosspostParentId ?? null,
    ...(p.removedByCategory ? {removed_by_category: p.removedByCategory} : {}),
  }
}

export function rawComment(c: CommentLike, postTitle: string): RawItem {
  return {
    name: c.id, kind: 'comment', subreddit: c.subredditName, author: c.authorName || '[deleted]',
    permalink: c.permalink, title: postTitle, body: c.body, url: null, thumbnail: null, is_self: null,
    num_comments: null, num_reports: c.numReports, user_reports: c.userReportReasons,
    mod_reports: c.modReports.map(r => [r.reason, r.author]), created_utc: secs(c.createdAt),
    locked: c.locked, ignore_reports: c.ignoringReports, removed: c.removed || c.spam, approved: c.approved,
    parent_id: c.parentId,
  }
}

export async function handleRpc(body: unknown, reddit: RedditLike, subreddit: string, reasonCounts?: ReasonCounts, claim?: Claim): Promise<unknown> {
  if (typeof body !== 'object' || body === null) throw new RpcError(400, 'expected a JSON object')
  const {op, args = {}} = body as {op?: unknown; args?: Record<string, unknown>}
  const a = args as Record<string, unknown>
  // The install only acts in its own subreddit. Anything naming another one is a misrouted call.
  const ownSub = (v: unknown) => {
    if (v !== undefined && str(v, 'subreddit').toLowerCase() !== subreddit.toLowerCase())
      throw new RpcError(403, `this install is for r/${subreddit}`)
  }
  const thing = async (v: unknown) => {
    const id = thingId(v)
    let t: PostLike | CommentLike
    try {
      t = id.startsWith('t3_') ? await reddit.getPostById(id as `t3_${string}`) : await reddit.getCommentById(id as `t1_${string}`)
    } catch {
      throw new RpcError(404, `${id} not found`)
    }
    if (t.subredditName.toLowerCase() !== subreddit.toLowerCase()) throw new RpcError(403, `${id} is not in r/${subreddit}`)
    return t
  }
  const titles = new Map<string, string>()
  const titleOf = async (postId: string) => {
    if (!titles.has(postId)) titles.set(postId, (await reddit.getPostById(postId as `t3_${string}`)).title)
    return titles.get(postId)!
  }
  const raw = async (t: PostLike | CommentLike) => {
    const item = isPost(t) ? rawPost(t) : rawComment(t, await titleOf(t.postId))
    if (reasonCounts && item.user_reports.length)
      item.user_reports = withCounts(t.userReportReasons, item.num_reports - item.mod_reports.length, await reasonCounts(t.id))
    return item
  }

  const by = typeof op === 'string' && op in NEEDS ? await actingMod(reddit, subreddit, op, a.actingMod) : ''

  switch (op) {
    case 'repostRisk': {
      const post = await thing(a.id)
      if (!isPost(post)) throw new RpcError(400,'a post is required')
      return repostRisk(reddit,post)
    }
    case 'mailList':
    case 'mailOpen':
    case 'mailReply':
    case 'mailFollowup':
    case 'mailReopen':
    case 'mailNote':
    case 'mailUnban':
    case 'mailResolve': {
      if (op === 'mailUnban') await actingMod(reddit, subreddit, 'ban', a.actingMod)
      if (op === 'mailResolve' && a.post !== undefined) await actingMod(reddit, subreddit, 'approve', a.actingMod)
      ownSub(a.subreddit)
      if (!by || !a.subreddit) throw new RpcError(403, 'missing mail context')
      try {
        return await mailAction(reddit.modMail, op, a, subreddit, thing, claim, async p=>repostRisk(reddit,p), reddit)
      } catch (err) {
        if (err instanceof MailError) throw new RpcError(409, err.message || 'reopen this thread in Reddit')
        throw new RpcError(503, 'mail request unconfirmed')
      }
    }
    case 'whoami':
      return {appUser: (await reddit.getAppUser())?.username ?? null, subreddit}
    case 'reports': {
      const limit = Math.min(Math.max(Number(a.limit ?? 100) || 100, 1), 100)
      const items = await reddit.getReports({type: 'all', subreddit, limit}).get(limit)
      return {items: await Promise.all(items.map(raw))}
    }
    case 'recentPosts': {
      // Visible posts only, to find the thread already open on a topic.
      const posts = await reddit.getNewPosts?.({subredditName: subreddit, limit: 300, pageSize: 100}).get(300) ?? []
      return {items: posts.filter(p => p.subredditName.toLowerCase() === subreddit.toLowerCase() && !p.removed && !p.spam &&
        !p.removedByCategory && p.authorName && p.authorName !== '[deleted]').map(p => ({
        id: p.id, title: p.title.slice(0, 300), body: (p.body ?? '').slice(0, 300),
        created: p.createdAt.getTime() / 1000, comments: p.numberOfComments, flair: p.flair?.text ?? ''}))}
    }
    case 'authorComments': {
      // What the author added to their own post, such as how they made something.
      const post = await thing(a.id)
      if (!isPost(post) || !post.authorName || post.authorName === '[deleted]' || !reddit.getCommentsByUser) return {items: []}
      const recent = await reddit.getCommentsByUser({username: post.authorName, sort: 'new', limit: 100, pageSize: 100}).get(100)
      return {items: recent.filter(c => c.postId === post.id && !c.removed && !c.spam).map(c => c.body.slice(0, 2500)).slice(-10)}
    }
    case 'participation': {
      // Count local activity only. A bounded sample cannot prove inactivity or promotion.
      const post = await thing(a.id)
      if (!isPost(post) || post.id !== a.id || !reddit.getCommentsByUser || !reddit.getPostsByUser ||
          !post.authorName || post.authorName === '[deleted]') return {}
      const args = {username: post.authorName, sort:'new' as const, limit:100, pageSize:100}
      const [posts, comments] = await Promise.all([
        reddit.getPostsByUser(args).get(100), reddit.getCommentsByUser(args).get(100)
      ])
      const local = (t: PostLike|CommentLike) => t.subredditName.toLowerCase() === subreddit.toLowerCase() &&
        t.authorName.toLowerCase() === post.authorName.toLowerCase() && t.createdAt < post.createdAt
      const earlier = posts.filter(local)
      const own = new Set(earlier.map(p => p.id))
      const threads = new Set(comments.filter(local).map(c => c.postId).filter(id => id !== post.id && !own.has(id)))
      const week = earlier.filter(p => post.createdAt.getTime() - p.createdAt.getTime() <= 7*86400000)
      return {sample:{other_threads_in_sample: threads.size, earlier_posts_in_week: week.length,
                      limited: posts.length >= 100 || comments.length >= 100}}
    }
    case 'crosspostContext': {
      // No caller-supplied foreign IDs or URLs. Read public text only from
      // the native parent of a post that belongs to this installation.
      const local = await thing(a.id)
      if (!isPost(local) || !reddit.getSubredditByName || local.id !== a.id) return {}
      const id = local.crosspostParentId
      if (!id || !/^t3_[a-z0-9]{1,16}$/.test(id) || id === local.id) return {}
      const p = await reddit.getPostById(id as `t3_${string}`)
      if (p.id !== id || p.crosspostParentId || p.nsfw !== false || p.quarantined ||
          p.removed || p.spam || p.removedByCategory || !p.authorName || p.authorName === '[deleted]' ||
          !p.title || p.body === '[removed]' || p.body === '[deleted]') return {}
      const sub = await reddit.getSubredditByName(p.subredditName)
      if (sub.type !== 'public' || sub.nsfw !== false || sub.name.toLowerCase() !== p.subredditName.toLowerCase()) return {}
      return {source: {id, community: sub.name, title: p.title, body: p.body ?? '',
        media: !!p.gallery?.length || !!(p.url && !p.url.includes(p.permalink))}}
    }
    case 'state':
      return {item: await raw(await thing(a.id))}
    case 'commentExtras': {
      const c = await thing(a.id)
      if (isPost(c)) return {}
      const out: Record<string, unknown> = {}
      if (c.parentId.startsWith('t1_')) {
        try {
          const parent = await reddit.getCommentById(c.parentId as `t1_${string}`)
          out.parent = {author: parent.authorName || '[deleted]', body: parent.body, parent_id: parent.parentId}
        } catch {
          // A deleted parent just means the card has no reply context.
        }
      }
      out.post = rawPost(await reddit.getPostById(c.postId as `t3_${string}`))
      return out
    }
    case 'approve':
      await (await thing(a.id)).approve()
      return {}
    case 'remove': {
      const t = await thing(a.id)
      await t.remove(bool(a.spam, 'spam'))
      const note = typeof a.modNote === 'string' ? a.modNote.trim() : ''
      const tag = ` (u/${by})`
      try {
        await t.addRemovalNote({reasonId: '', modNote: note ? note.slice(0, 100 - tag.length) + tag : `u/${by}`})
      } catch (err) {
        // A note the mod wrote should not vanish quietly; the name alone is not worth failing over.
        if (note) throw err
      }
      return {}
    }
    case 'lock': {
      const t = await thing(a.id)
      await (bool(a.locked, 'locked') ? t.lock() : t.unlock())
      return {}
    }
    case 'ignoreReports': {
      const t = await thing(a.id)
      await (bool(a.ignored, 'ignored') ? t.ignoreReports() : t.unignoreReports())
      return {}
    }
    case 'reply': {
      const t = await thing(a.id)
      const reply = await reddit.submitComment({id: t.id as `t1_${string}` | `t3_${string}`, text: str(a.body, 'body'), runAs: 'APP'})
      // Stickying only works on a top-level comment, so a reply to a comment is just distinguished.
      try {
        await reply.distinguish(a.sticky === true && isPost(t))
      } catch {
        // The reply still stands without the badge.
      }
      if (a.lock === true) {
        try {
          const post = isPost(t) ? t : await reddit.getPostById(t.postId as `t3_${string}`)
          await post.lock()
        } catch {
          // The reply is what was asked for; a failed lock shows up on the card's next refresh.
        }
      }
      return {permalink: reply.permalink}
    }
    case 'ban': {
      ownSub(a.subreddit)
      const days = a.durationDays
      await reddit.banUser({
        subredditName: subreddit,
        username: str(a.username, 'username'),
        ...(typeof days === 'number' && days > 0 ? {duration: days} : {}),
        ...(typeof a.reason === 'string' && a.reason.trim() ? {reason: a.reason.trim()} : {}),
        note: [typeof a.note === 'string' ? a.note.trim() : '', `u/${by}`].filter(Boolean).join(' '),
        ...(typeof a.message === 'string' && a.message.trim() ? {message: a.message.trim()} : {}),
      })
      return {}
    }
    case 'modmail': {
      ownSub(a.subreddit)
      const res = await reddit.modMail.createConversation({
        subredditName: subreddit,
        subject: str(a.subject, 'subject').trim(),
        body: str(a.body, 'body').trim(),
        to: str(a.recipient, 'recipient').trim(),
        isAuthorHidden: a.authorHidden === true,
      })
      return {conversationId: res.conversation.id ?? null}
    }
    case 'wiki': {
      ownSub(a.subreddit)
      try {
        return {content: (await reddit.getWikiPage(subreddit, str(a.page, 'page'))).content}
      } catch {
        return {content: null}
      }
    }
    case 'feedbackRequest': {
      const action = str(a.action, 'action')
      if (!['preview', 'draft', 'publish'].includes(action)) throw new RpcError(400, `unknown feedback action: ${action}`)
      const request = {id: str(a.id, 'id'), action, ...(a.draftedAt === undefined ? {} : {draftedAt: str(a.draftedAt, 'draftedAt')})}
      const page = {
        subredditName: subreddit, page: FEEDBACK_REQUEST_PAGE,
        content: JSON.stringify(request), reason: `u/${by} asked for a feedback ${action}`,
      }
      try {
        await reddit.updateWikiPage(page)
      } catch {
        await reddit.createWikiPage(page)
      }
      await reddit.updateWikiPageSettings({subredditName: subreddit, page: FEEDBACK_REQUEST_PAGE, listed: false, permLevel: MODS_ONLY})
      return {}
    }
    case 'rules': {
      ownSub(a.subreddit)
      try {
        const rules = await reddit.getRules(subreddit)
        return {rules: rules.map(r => ({short_name: r.shortName, description: r.description}))}
      } catch {
        // Reddit's client refuses a rule without a description; the bot then has no rule reasons.
        return {rules: []}
      }
    }
    case 'modlog': {
      ownSub(a.subreddit)
      const limit = Math.min(Math.max(Number(a.limit ?? 100) || 100, 1), 500)
      const actions = await reddit.getModerationLog({subredditName: subreddit, limit, pageSize: Math.min(limit, 100)}).get(limit)
      return {
        entries: actions.map(x => ({
          action: x.type, mod: x.moderatorName, created_utc: secs(x.createdAt),
          details: x.details ?? null, target_fullname: x.target?.id ?? null,
        })),
      }
    }
    default:
      throw new RpcError(400, `unknown op: ${String(op)}`)
  }
}
