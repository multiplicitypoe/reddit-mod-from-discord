import type {ConversationUserData} from '@devvit/reddit'
import type {CommentLike, PostLike} from './rpc.ts'

export type Lookup = (id: string) => Promise<PostLike | CommentLike>
type Item = {id: string; linked: boolean; label: string; status: string; excerpt?:string; path?:string; restorable?:boolean}

// Parse only canonical permalinks. Never follow a URL supplied in modmail.
function fromLink(link: string, sub: string): string | undefined {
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

export async function mailContext(
  lookup: Lookup, sub: string, sender: string, subject: string, message: string, user?: ConversationUserData,
): Promise<Item[]> {
  const text = subject + '\n' + message
  if (!/\b(?:posts?|comments?|removed?|removal|hidden|approved?|approval|filter(?:ed)?|disappeared|visible|showing)\b/i.test(text)
    || /\b(?:ban(?:ned|s)?|muted?|reporting|harass\w*|threat\w*|scam\w*|dox\w*)\b/i.test(text)) return []
  if (/\b(?:appeal|report(?:s|ed)?)\b/i.test(text) &&
      !/\b(?:removed?|removal|filtered|hidden|disappeared|wrongly reported|falsely reported)\b/i.test(text)) return []
  const links = text.match(/https?:\/\/[^\s<>\])]+/gi) ?? []
  const ids = new Set<string>()
  for (const link of links) {
    const id = fromLink(link.replace(/[.,!]+$/, ''), sub)
    if (id) ids.add(id)
  }
  const linked = ids.size > 0
  // Keep a guess labelled as such. Unknown links must never be substituted.
  if (!links.length && user?.name?.toLowerCase() === sender.toLowerCase()) {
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
  const results: Item[] = []
  for (const id of Array.from(ids).slice(0,linked ? 2 : 6)) {
    if (results.length===2) break
    try {
      const item = await lookup(id)
      if (item.id !== id || item.subredditName.toLowerCase() !== sub.toLowerCase() ||
          !item.authorName || item.authorName.toLowerCase() !== sender.toLowerCase()) continue
      const category = 'removedByCategory' in item && item.removedByCategory
      const status = category === 'automod_filtered' ? 'filtered' : category || item.removed || item.spam ?
        'removed' : item.approved ? 'approved' : 'no removal shown'
      if (!linked && (Date.now() - item.createdAt.getTime() > 7*86400000 || status === 'no removal shown')) continue
      const detail:Item = {id,linked,label:('title' in item ? item.title : item.body).slice(0,300),status}
      if (item.permalink && /^\/r\/\w+\/comments\/[a-z0-9]+\/[a-z0-9_/-]*$/i.test(item.permalink)) detail.path=item.permalink
      if ('title' in item && item.body) detail.excerpt=item.body.slice(0,1300)
      if (links.length<=1 && ('title' in item ? canRestore(item) :
          linked && canRestoreComment(item) && detail.path)) detail.restorable=true
      results.push(detail)
    } catch {
      // Missing content must never block reading the conversation.
    }
  }
  return results
}

export function canRestore(item:PostLike) {
  return ['moderator','automod_filtered'].includes(item.removedByCategory??'') && !item.approved && !item.spam &&
    !item.locked && !item.ignoringReports && item.numberOfReports<=0 && !item.userReportReasons.length &&
    !item.modReports.length && !item.crosspostParentId && !item.archived && !item.nsfw && !item.edited &&
    Date.now()-item.createdAt.getTime()<7*86400000
}

export function canRestoreComment(item:CommentLike) {
  const age = Date.now()-item.createdAt.getTime()
  return item.id.startsWith('t1_') && item.removed && !item.approved && !item.spam &&
    !item.locked && !item.ignoringReports && item.edited===false && item.numReports===0 &&
    !item.userReportReasons.length && !item.modReports.length && age>=0 && age<7*86400000 &&
    !!item.body.trim() && item.body.length<=300 && !/^\[(removed|deleted)\]$/i.test(item.body.trim())
}
