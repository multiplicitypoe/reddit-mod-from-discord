import type {PostLike, RedditLike} from './rpc.ts'

/** Only compare the same author's posts in the installation's community. */
export async function repostRisk(reddit: RedditLike, post: PostLike) {
  if (!reddit.getPostsByUser || !post.authorName || post.authorName === '[deleted]') throw Error('author unavailable')
  const recent = await reddit.getPostsByUser({username:post.authorName,sort:'new',limit:25,pageSize:25}).get(25)
  const clean = (s:string) => s.toLowerCase().replace(/[^\p{L}\p{N}]/gu,'')
  const title=clean(post.title), text=clean(post.body??'').slice(0,100)
  const local=recent.filter(p=>p.id!==post.id && p.subredditName.toLowerCase()===post.subredditName.toLowerCase())
  const matches=(p:PostLike)=> (!!title && clean(p.title)===title) ||
      (text.length===100 && clean(p.body??'').startsWith(text))
  const copies=local.filter(matches)
  const frequent=local.filter(p=>Math.abs(p.createdAt.getTime()-post.createdAt.getTime())<86400000).length>=3
  const visible=(p:PostLike)=>p.authorName?.toLowerCase()===post.authorName.toLowerCase() &&
    !p.removed && !p.removedByCategory && !p.spam && !p.nsfw && !p.archived &&
    p.body!=='[removed]' && p.body!=='[deleted]' && p.createdAt>=post.createdAt
  // Profile listings can be stale. Only link a live replacement after a direct read.
  const copy=copies.find(p=>visible(p) && /^t3_[a-z0-9]+$/.test(p.id))
  if (copy) {
    try {
      const live=await reddit.getPostById(copy.id as `t3_${string}`)
      if (live.id===copy.id && live.subredditName.toLowerCase()===post.subredditName.toLowerCase() &&
          matches(live) && visible(live))
        return {duplicate:true,frequent,replacement:live.id,match:live.title===post.title ? (live.body===post.body?'same':'title') : 'similar'}
    } catch { /* Still block the restore, without claiming another post is live. */ }
  }
  return {duplicate:copies.length>0,frequent}
}
