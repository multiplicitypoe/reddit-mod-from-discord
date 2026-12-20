import type {PostLike, RedditLike} from './rpc.ts'

/** Check only the author of a local post. Return no cross-community activity. */
export async function repostRisk(reddit: RedditLike, post: PostLike) {
  if (!reddit.getPostsByUser || !post.authorName || post.authorName === '[deleted]') throw Error('author unavailable')
  const recent = await reddit.getPostsByUser({username:post.authorName,sort:'new',limit:25,pageSize:25}).get(25)
  const clean = (s:string) => s.toLowerCase().replace(/[^\p{L}\p{N}]/gu,'')
  const title=clean(post.title), text=clean(post.body??'').slice(0,100)
  const local=recent.filter(p=>p.id!==post.id && p.subredditName.toLowerCase()===post.subredditName.toLowerCase())
  const duplicate=local.some(p=>clean(p.title)===title || (text.length===100 && clean(p.body??'').startsWith(text)))
  const frequent=local.filter(p=>Math.abs(p.createdAt.getTime()-post.createdAt.getTime())<86400000).length>=3
  return {duplicate,frequent}
}
