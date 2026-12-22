import {reddit} from '@devvit/web/server'

// The relay can only ask about an active, reported discussion in this installation.
// Return short public excerpts with stable references. Never include private reports.
export async function discussionEvidence(sub: string, id: unknown, api = reddit, brief = false, followup = false, authorContext = false) {
  const empty = {replies: []}
  if (typeof id !== 'string' || !/^t3_[a-z0-9]{3,16}$/.test(id)) return empty
  const post = await api.getPostById(id as `t3_${string}`)
  // A report threshold can move the post into an AutoMod hold and clear
  // the reports. Only return the author's own public context in that case.
  const held = brief && authorContext && post.removedByCategory === 'automod_filtered'
  if (post.id !== id || post.subredditName.toLowerCase() !== sub.toLowerCase() ||
      !post.authorId || post.authorName === '[deleted]' || post.nsfw || post.spam ||
      post.ignoringReports || (post.approved && !(brief && post.numberOfReports > 0)) ||
      (!held && (post.removed || post.removedByCategory || !(post.numberOfReports > 0 &&
        (brief || post.score > 500 || post.numberOfComments > 100))))) return empty

  const limit=brief?10:35
  const comments = held ? [] : await api.getComments({postId:post.id, sort:brief && followup?'new':'top', depth:1, limit, pageSize:limit}).get(limit)
  const visible = (c: typeof comments[number]) =>
    c.postId === id && c.subredditName.toLowerCase() === sub.toLowerCase() &&
    c.authorId && c.authorName !== '[deleted]' && !c.spam && !c.removed && !c.bannedAtUtc &&
    !c.collapsedBecauseCrowdControl && !c.numReports && c.body.trim().length >= (brief?2:40) &&
    !/^\s*\[(?:deleted|removed)\]/i.test(c.body)
  const replies = comments.filter(c => c.parentId === id && visible(c))
    .map(c=>({id:c.id, text:c.body.slice(0,brief?220:650)}))
  const result = {post:post.id, title:post.title, body:held?'':(post.body??'').slice(0,900), replies}
  if (!brief || !authorContext || !post.authorName) return result
  // A creator often answers a question in a nested reply. Only return their
  // public words in this thread, even if the listing contains other activity.
  const own = (c: typeof comments[number]) => c.authorId === post.authorId && visible(c)
  let recent: typeof comments = []
  try {
    recent = await api.getCommentsByUser({username:post.authorName,sort:'new',limit:25,pageSize:25}).get(25)
  } catch {
    // Top level evidence remains useful when the profile is unavailable.
  }
  const selected = new Map([...recent, ...comments].filter(own).map(c=>[c.id,c.body.slice(0,360)]))
  return {...result, replies: replies.filter(r=>!selected.has(r.id)), authorReplies:[...selected.values()].slice(0,3)}

}

// Return only a verified jump target. Never pass the rest of the thread to the relay.
export async function questionCopy(sub:string, id:unknown, api=reddit) {
  if (typeof id!=='string' || !/^t3_[a-z0-9]{3,16}$/.test(id)) return {}
  const post=await api.getPostById(id as `t3_${string}`)
  if (post.id!==id || post.subredditName.toLowerCase()!==sub.toLowerCase() ||
      post.removedByCategory!=='moderator' || post.approved || post.nsfw || post.spam ||
      !post.authorId || !post.authorName || post.authorName==='[deleted]') return {}
  const pins=await api.getHotPosts({subredditName:sub,limit:10,pageSize:10}).get(10)
  const thread=pins.find(p=>p.stickied && !p.removed && !p.removedByCategory && !p.locked && !p.archived &&
    p.subredditName.toLowerCase()===sub.toLowerCase() && /^Questions Thread\b/i.test(p.title))
  if (!thread) return {}
  const body=post.body?.trim()??''
  const title=post.title.trim()
  const heading='u/'+post.authorName+' asks:'
  const comments=await api.getComments({postId:thread.id,sort:'new',depth:1,limit:100,pageSize:100}).get(100)
  const matches=comments.filter(c=>{
    if (c.postId!==thread.id || c.parentId!==thread.id || c.subredditName.toLowerCase()!==sub.toLowerCase() ||
        c.spam || c.removed || c.bannedAtUtc || c.collapsedBecauseCrowdControl || !c.authorId ||
        c.createdAt<post.createdAt || !c.body.startsWith(heading+'\n\n')) return false
    const text=c.body.slice(heading.length+2).split('\n\n---\n\n')[0]!
    const unescaped=text.split('\n\n')[0]!.replace(/^\*\*|\*\*$/g,'').replace(/\\(.)/g,'$1')
    const sameBody=body.length>=24 && ('\n\n'+text+'\n\n').includes('\n\n'+body+'\n\n')
    const sameImage=/^https:\/\/i\.redd\.it\/[a-z0-9]+\.(png|jpe?g|webp)$/i.test(post.url) &&
      text.includes(']('+post.url+')')
    return sameImage || sameBody || (!body && title.length>=24 && unescaped===title && !/^\[.*\]$/.test(title))
  })
  const hit=matches[0]
  if (matches.length!==1 || !hit) return {}
  const mods=await api.getModerators({subredditName:sub,username:hit.authorName}).get(5)
  if (!mods.some(m=>m.username.toLowerCase()===hit.authorName.toLowerCase())) return {}
  return {post:id, thread:thread.id, comment:hit.id}
}
