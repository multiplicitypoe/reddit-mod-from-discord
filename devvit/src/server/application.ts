import type {CommentLike,PostLike,RedditLike} from './rpc.ts'

// Use only the member on a verified application. Never return activity in unrelated subs.
export function isApplication(subject?:string) {
  return subject?.trim().toLowerCase()==='[apply] mod application'
}

export function formAnswers(body:string) {
  const parts=body.trim().split(/^\*\*([1-5])\. [^\n]+\?\*\*\s*$/gm)
  return parts.length===11 && !parts[0] && [1,2,3,4,5].every(i=>
    parts[2*i-1]===String(i) && parts[2*i]?.trim())
}

const limit=1000
export async function contributions(reddit:RedditLike,username:string,communities:readonly string[]) {
  if (!reddit.getCommentsByUser || !reddit.getPostsByUser) throw Error('listing unavailable')
  const args={username,sort:'new' as const,limit,pageSize:100}
  const [comments,posts]=await Promise.all([
    reddit.getCommentsByUser(args).get(limit),reddit.getPostsByUser(args).get(limit)])
  const seen=new Set<string>()
  const activity=communities.map(sub=>({sub,posts:0,comments:0}))
  const days=new Set<string>()
  const sample=[]
  let partial=false, size=0
  for (const item of [...comments,...posts].sort((a,b)=>b.createdAt.getTime()-a.createdAt.getTime())) {
    if (seen.has(item.id)) continue
    seen.add(item.id)
    if (!item.subredditName || item.authorName?.toLowerCase()!==username.toLowerCase()) {
      partial=true
      continue
    }
    const group=activity.find(g=>g.sub===item.subredditName.toLowerCase())
    if (!group) continue
    const date=item.createdAt.toISOString().slice(0,10)
    const post='title' in item
    if (post) group.posts++
    else group.comments++
    if (Date.now()-item.createdAt.getTime()<=90*86400000) days.add(date)
    const text=(post ? item.title+'\n'+(item.body||'') : item.body)?.trim()
    if (!text || /^\[(deleted|removed)\]/i.test(text) || text.length>10000 || size+text.length>220000 ||
        !/^t[13]_[a-z0-9]+$/.test(item.id) || (post && item.nsfw)) continue
    size+=text.length
    sample.push({id:item.id,date,text})
  }
  return {comments:comments.length,posts:posts.length,activity,days:days.size,sample,
    limited:partial || comments.length>=limit || posts.length>=limit || (!posts.length && !comments.length)}
}

// Read the original again and supply the immediate parent. No arbitrary lookup by username.
export async function example(reddit:RedditLike,username:string,communities:readonly string[],id:string) {
  if (!/^t[13]_[a-z0-9]+$/.test(id)) return
  const post=id.startsWith('t3_')
  const item:PostLike|CommentLike=post ? await reddit.getPostById(id as `t3_${string}`) :
    await reddit.getCommentById(id as `t1_${string}`)
  if (item.id!==id || !communities.includes(item.subredditName.toLowerCase()) ||
      item.authorName.toLowerCase()!==username.toLowerCase()) return
  const root='title' in item ? item : await reddit.getPostById(item.postId as `t3_${string}`)
  if (root.subredditName!==item.subredditName || root.nsfw || !root.title ||
      !/^t3_[a-z0-9]+$/.test(root.id) || (!('title' in item) && root.id!==item.postId)) return
  const url='https://www.reddit.com/comments/'+root.id.slice(3)+'/'+(post?'':'_/'+id.slice(3)+'/')
  const text=('title' in item ? item.title+'\n'+(item.body||'') : item.body)?.trim()
  if (!text || text.length>10000) return
  let parent=''
  if (!('title' in item)) {
    if (item.parentId===root.id) parent=root.body||''
    else {
      if (!/^t1_[a-z0-9]+$/.test(item.parentId)) return
      const prior=await reddit.getCommentById(item.parentId as `t1_${string}`)
      if (prior.id!==item.parentId || prior.subredditName!==item.subredditName ||
          prior.postId!==root.id || !prior.body?.trim()) return
      parent=prior.body
    }
    if (parent.length>2000 || /^\[(deleted|removed)\]/i.test(parent.trim())) return
  }
  return {text,parent,title:root.title,url}
}
