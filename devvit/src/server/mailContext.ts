import {repostRisk} from './repostRisk.ts'
import {createHash} from 'node:crypto'
import type {ConversationUserData} from '@devvit/reddit'
import type {CommentLike, PostLike, RedditLike} from './rpc.ts'

export type Lookup = (id: string) => Promise<PostLike | CommentLike>
type Item = {restoreBlock?:'duplicate'|'frequent'|'unavailable'; replacement?:string; match?:string; id: string; linked: boolean; differentAuthor?:boolean; label: string; status: string; excerpt?:string; path?:string; restorable?:boolean; notice?:string; noticePath?:string; edited?:boolean; contentHash?:string}

// Parse only canonical permalinks. Never follow a URL supplied in modmail.
export function fromLink(link: string, sub: string): string | undefined {
  let url: URL
  try { url = new URL(link, 'https://www.reddit.com') } catch { return }
  if (!['https:', 'http:'].includes(url.protocol)) return
  if (url.hostname === 'redd.it' && /^\/[a-z0-9]+\/?$/i.test(url.pathname))
    return 't3_' + url.pathname.split('/')[1]!.toLowerCase()
  if (!/^(?:(?:old|new|www|np|m)\.)?reddit\.com$/.test(url.hostname)) return
  const m = /^\/r\/(\w+)\/comments\/([a-z0-9]+)(?:\/[^/]+(?:\/([a-z0-9]+))?)?\/?$/i.exec(url.pathname)
  if (!m || m[1]!.toLowerCase() !== sub.toLowerCase() || url.searchParams.has('comment')) return
  return m[3] ? 't1_' + m[3].toLowerCase() : 't3_' + m[2]!.toLowerCase()
}

// A share link hides which post it opens, and a link to another site says nothing about the post.
// Neither should stop us from suggesting their newest one. Any other Reddit link names something we couldn't match.
function saysNothing(link: string, sub: string): boolean {
  let url: URL
  try { url = new URL(link) } catch { return false }
  if (/^(?:(?:old|new|www|np|m)\.)?reddit\.com$/.test(url.hostname))
    return url.pathname.toLowerCase().startsWith(`/r/${sub.toLowerCase()}/s/`)
  return !/redd/i.test(url.hostname)
}

export async function mailContext(
  lookup: Lookup, sub: string, sender: string, subject: string, message: string, user?: ConversationUserData, reddit?: RedditLike,
): Promise<Item[]> {
  const text = subject + '\n' + message
  const links = text.match(/https?:\/\/[^\s<>\])]+/gi) ?? []
  const lock = /\b(?:locked|lock|unlock|locking)\b/i.test(text)
  if ((!links.length && !lock && !/\b(?:posts?|comments?|removed?|removal|hidden|approved?|approval|filter(?:ed)?|disappeared|visible|showing)\b/i.test(text))
    || (/\b(?:ban(?:ned|s)?|muted?|reporting|harass\w*|threat\w*|scam\w*|dox\w*)\b/i.test(text) &&
      // A subject like "my post got locked" names the topic, whatever words the message goes on to use.
      (!/\bpost\b.*\b(?:un)?lock(?:ed|ing)?\b/i.test(subject) || /\bban(?:ned|s)?\b/i.test(text)))) return []
  if (/\b(?:appeal|report(?:s|ed)?)\b/i.test(text) &&
      !/\b(?:removed?|removal|filtered|hidden|disappeared|wrongly reported|falsely reported|my post (?:was|got|is|has been|keeps getting) (?:mass )?reported)\b/i.test(text)) return []
  const ids = new Set<string>()
  for (const link of links) {
    const id = fromLink(link.replace(/[.,!]+$/, ''), sub)
    if (id) ids.add(id)
  }
  const linked = ids.size > 0
  // Keep a guess labelled as such. Unknown links must never be substituted.
  const guess = links.every(link => saysNothing(link, sub))
  if (guess && user?.name?.toLowerCase() === sender.toLowerCase()) {
    const comments = /\bcomments?\b/i.test(text)
    const posts = /\bposts?\b/i.test(text)
    const newest = (items: {date?:string|undefined;permalink?:string|undefined}[], prefix:string) =>
      items.sort((a,b)=>(b.date??'').localeCompare(a.date??''))
        .map(item=>item.permalink && fromLink(item.permalink,sub))
        .filter((id):id is string=>!!id && id.startsWith(prefix))
    const linksByKind = [newest(Object.values(user.recentPosts??{}),'t3_'),newest(Object.values(user.recentComments??{}),'t1_')]
    if (comments && !posts) linksByKind.shift()
    if (posts && !comments) linksByKind.pop()
    for (let i=0;i<3;i++) for (const group of linksByKind) if (group[i]) ids.add(group[i]!)
  }
  if (lock && guess && reddit?.getPostsByUser) {
    try {
      const recent=await reddit.getPostsByUser({username:sender,sort:'new',limit:25,pageSize:25}).get(25)
      for (const p of recent) {
        if (p.locked && p.authorName.toLowerCase()===sender.toLowerCase() &&
            p.subredditName.toLowerCase()===sub.toLowerCase()) ids.add(p.id)
      }
    } catch { /* The inbox's local history can still supply the post. */ }
  }
  let candidate:PostLike|undefined
  const results: Item[] = []
  for (const id of Array.from(ids).slice(0,linked ? 2 : 6)) {
    if (results.length===2) break
    try {
      let item = await lookup(id)
      if (item.id !== id || item.subredditName.toLowerCase() !== sub.toLowerCase()) continue
      let notice: CommentLike | undefined
      if (linked && !('title' in item) && item.authorName?.toLowerCase()==='automoderator' &&
          /^t1_[a-z0-9]+$/.test(item.parentId) && !item.removed && !item.spam) {
        notice=item
        item=await lookup(notice.parentId)
        if ('title' in item || item.id!==notice.parentId || item.postId!==notice.postId) continue
      }
      // People often link a reply they were shown under their own post.
      let reply = false
      if (linked && !notice && !('title' in item) && item.authorName?.toLowerCase()!==sender.toLowerCase()) {
        const post=await lookup(item.postId)
        if (!('title' in post) || post.id!==item.postId || post.authorName?.toLowerCase()!==sender.toLowerCase()) continue
        item=post
        reply=true
      }
      if (results.some(x=>x.id===item.id) || item.subredditName.toLowerCase() !== sub.toLowerCase() ||
          !item.authorName || item.authorName === '[deleted]') continue
      const differentAuthor = item.authorName.toLowerCase() !== sender.toLowerCase()
      // A member may use a second account to ask about a specific post. Show
      // the link as context, never use it as evidence of account ownership.
      if (differentAuthor && (!linked || !('title' in item) || notice || item.id!==id)) continue
      const category = 'removedByCategory' in item && item.removedByCategory
      const status = category === 'automod_filtered' ? 'filtered' : category || item.removed || item.spam || ('bannedAtUtc' in item && item.bannedAtUtc && !item.approved) ?
        'removed' : item.locked ? 'locked' : item.approved ? 'approved' : 'no removal shown'
      if (!linked && lock && (!item.locked || !('title' in item))) continue
      if (!linked && (Date.now() - item.createdAt.getTime() > 7*86400000 || status === 'no removal shown')) continue
      const detail:Item = {id:item.id,linked,label:('title' in item ? item.title : item.body).slice(0,300),status}
      if (item.permalink && /^\/r\/\w+\/comments\/[a-z0-9]+\/[a-z0-9_/-]*$/i.test(item.permalink)) detail.path=item.permalink
      if ('title' in item && item.body) detail.excerpt=item.body.slice(0,1300)
      if (notice) {
        detail.notice=notice.body.slice(0,320)
        if (/^\/r\/\w+\/comments\/[a-z0-9]+\/[a-z0-9_/-]*$/i.test(notice.permalink)) detail.noticePath=notice.permalink
      }
      if ('title' in item && (item.edited || (item.body?.length??0)>1300)) detail.contentHash=postDigest(item)
      if (item.edited) detail.edited=true
      if (differentAuthor) detail.differentAuthor=true
      if (!differentAuthor && !reply && (!linked || (ids.size===1 && links.every(x=>fromLink(x.replace(/[.,!]+$/, ''),sub)))) && ('title' in item ? canRestore(item) :
          linked && canRestoreComment(item) && detail.path)) detail.restorable=true
      if (detail.restorable && 'title' in item) candidate=item
      results.push(detail)
    } catch {
      // Missing content must never block reading the conversation.
    }
  }
  // Include the preflight in the revision so a new repost also invalidates old drafts.
  const one=results.length===1 && results[0]
  if (one && candidate && reddit) {
    try {
      const info=await repostRisk(reddit,candidate)
      if (info.duplicate || info.frequent) {
        one.restoreBlock=info.duplicate?'duplicate':'frequent'
        if (info.replacement && info.match) {one.replacement=info.replacement;one.match=info.match}
      }
    } catch { one.restoreBlock='unavailable' }
    if (one.restoreBlock) delete one.restorable
  }
  return results
}

export function postDigest(item:PostLike) {
  return createHash('sha256').update(JSON.stringify([item.title,item.body,item.url,!!item.edited])).digest('hex')
}

export function canRestore(item:PostLike) {
  return ['moderator','automod_filtered'].includes(item.removedByCategory??'') && !item.approved && !item.spam &&
    !item.locked && !item.ignoringReports && item.numberOfReports<=0 && !item.userReportReasons.length &&
    !item.modReports.length && !item.crosspostParentId && !item.archived && !item.nsfw &&
    Date.now()-item.createdAt.getTime()<7*86400000
}

export function canRestoreComment(item:CommentLike) {
  const age = Date.now()-item.createdAt.getTime()
  return item.id.startsWith('t1_') && (item.removed || (item.bannedAtUtc??0)>0) && !item.approved && !item.spam &&
    !item.locked && !item.ignoringReports && item.edited===false && item.numReports===0 &&
    !item.userReportReasons.length && !item.modReports.length && age>=0 && age<7*86400000 &&
    !!item.body.trim() && item.body.length<=300 && !/^\[(removed|deleted)\]$/i.test(item.body.trim())
}

export function accountQuestion(text:string) {
  return /\bshadow[ -]?ban\w*\b/i.test(text) ||
    (/\b(?:comments?|posts?|replies|posting)\b/i.test(text) &&
     /\b(?:delet\w*|hidden|disappear\w*|remov\w*|filters?|filtered|visible|visibility|show\w*|repl\w*|see|seeing)\b/i.test(text))
}

// Only exact names in unconditional removal lists. Never return the wiki or other names.
export function accountRules(content:string, member:string) {
  const kinds = new Set<string>()
  for (const section of content.split(/^---\s*$/m)) {
    if (!/^#\s*(?:AITOMOD-SHADOWBANS:|Shadowbanned users\b)/im.test(section)) continue
    const lines=section.split('\n').map(x=>x.trim()).filter(x=>x && !x.startsWith('#'))
    if (!lines.every(x=>/^(?:priority|author|action|action_reason):/i.test(x)) ||
        !lines.some(x=>/^action:\s*remove$/i.test(x))) continue
    const list=lines.find(x=>/^author:/i.test(x))?.match(/^author:\s*\[([^\]]*)\]$/i)?.[1]
    if (!list?.split(',').some(x=>x.trim().replace(/^['"]|['"]$/g,'').toLowerCase()===member.toLowerCase())) continue
    kinds.add(/^#\s*AITOMOD-SHADOWBANS:/im.test(section) ? 'conduct' :
      /ban[ -]?evasion/i.test(section) ? 'evasion' : 'other')
  }
  return [...kinds].sort()
}

// Separate from linked items. The sample can explain a pattern but must
// never supply a target for an approve, unban or reply action.
export function visibilitySample(sub:string,sender:string,request:string,user?:ConversationUserData) {
  return accountQuestion(request) ? recentItems(sub,sender,user) : []
}

// Their own newest items here. People often write about a post without linking it.
export function recentItems(sub:string,sender:string,user?:ConversationUserData) {
  if (!user?.name || user.name.toLowerCase()!==sender.toLowerCase()) return []
  const items=new Map<string,string>()
  for (const [listing,prefix] of [[user.recentComments,'t1_'],[user.recentPosts,'t3_']] as const) {
    for (const row of Object.values(listing??{})) {
      const id=row.permalink && fromLink(row.permalink,sub)
      if (row.permalink && id?.startsWith(prefix) && id.length<=19) {
        const path=new URL(row.permalink,'https://www.reddit.com').pathname
        if (/^\/r\/\w+\/comments\/[a-z0-9_/-]+$/i.test(path)) items.set(id,path)
      }
    }
  }
  return [...items].slice(0,20).map(([id,path])=>({id,path}))
}
