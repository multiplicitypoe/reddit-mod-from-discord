import {reddit, redis} from '@devvit/web/server'

export type Event = {
  action?: string; actionedAt?: string; moderator?: {name: string}
  targetPost?: {id: string; score: number; numComments: number}
  targetComment?: {id: string; postId: string}
}
const list = 'discussion:checks'
const busy = (score: number, replies: number) => score >= 200 || replies >= 50
const hour = 3600000

export async function recordDiscussion(e: Event, db = redis, api = reddit) {
  const score = Date.parse(e.actionedAt ?? '')
  if (!(score <= Date.now() && score > Date.now() - 2*hour)) return
  const post = e.targetPost
  if (e.action === 'removelink' && post?.id && busy(post.score, post.numComments)) {
    const id = post.id.replace(/^t3_/, '')
    if (/^[a-z0-9]+$/.test(id)) await db.zAdd(list, {member:'removed:t3_'+id, score})
    return
  }
  const c = e.targetComment
  if (e.action !== 'removecomment' || !c?.id || !c.postId || !e.moderator?.name ||
      /^(automoderator|reddit|anti-evil operations)$/i.test(e.moderator.name)) return
  const id = `t3_${c.postId.replace(/^t3_/, '')}` as const
  const key = 'discussion:recent:'+id
  await db.zAdd(key, {member:'t1_'+c.id.replace(/^t1_/, ''), score})
  await db.expire(key, 7200)
  if (await db.zCard(key) < 2 || !await db.set(key+':checking','1',{nx:true,expiration:new Date(Date.now()+600000)})) return
  const current = await api.getPostById(id)
  if (!busy(current.score,current.numberOfComments)) return
  const authors = new Set<string>()
  for (const row of await db.zRange(key,0,5,{by:'rank',reverse:true})) {
    if (row.score <= Date.now()-2*hour) continue
    const comment = await api.getCommentById(row.member as `t1_${string}`)
    if (comment.postId === id && comment.removed && !comment.approved && !comment.spam &&
        comment.authorId && comment.authorName !== '[deleted]') authors.add(comment.authorId)
    if (authors.size >= 2) {
      await db.zAdd(list,{member:'replies:'+id,score})
      return
    }
  }
}

// Use only the authenticated installation's own queue. Never accept caller-supplied IDs or subreddits.
export async function reviewQueue(subreddit: string, db = redis, api = reddit) {
  const queue = await api.getModQueue({type:'post',subreddit,limit:100}).get(100)
  await db.zRemRangeByScore(list,0,Date.now()-6*hour)
  const entries = await db.zRange(list,0,49,{by:'rank',reverse:true})
  const held = queue.filter(p=>!p.approved && ['automod_filtered','reddit'].includes(p.removedByCategory??'') &&
    p.authorName && p.authorName !== '[deleted]' && p.createdAt.getTime()<=Date.now()-900000)
    .map(p=>({id:p.id,created:Math.floor(p.createdAt.getTime()/1000),busy:busy(p.score,p.numberOfComments)}))
  return {entries,held,full:queue.length===100}
}
