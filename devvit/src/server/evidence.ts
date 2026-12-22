import {reddit} from '@devvit/web/server'

// The relay can only ask about an active, reported discussion in this installation.
// Return short public excerpts with stable references. Never include private reports.
export async function discussionEvidence(sub: string, id: unknown, api = reddit, brief = false, followup = false) {
  const empty = {replies: []}
  if (typeof id !== 'string' || !/^t3_[a-z0-9]{3,16}$/.test(id)) return empty
  const post = await api.getPostById(id as `t3_${string}`)
  if (post.id !== id || post.subredditName.toLowerCase() !== sub.toLowerCase() ||
      !post.authorId || post.authorName === '[deleted]' || post.nsfw || post.spam ||
      post.removed || post.removedByCategory || post.ignoringReports || post.approved ||
      !(post.numberOfReports > 0 && (brief || post.score > 500 || post.numberOfComments > 100))) return empty

  const limit=brief?5:35
  const comments = await api.getComments({postId:post.id, sort:brief && followup?'new':'top', depth:1, limit, pageSize:limit}).get(limit)
  const replies = comments.filter(c =>
    c.postId === id && c.parentId === id && c.subredditName.toLowerCase() === sub.toLowerCase() &&
    c.authorId && c.authorName !== '[deleted]' && !c.spam && !c.removed && !c.bannedAtUtc &&
    !c.collapsedBecauseCrowdControl && !c.numReports && c.body.trim().length >= (brief?8:40) &&
    !/^\s*\[(?:deleted|removed)\]/i.test(c.body)
  ).map(c=>({id:c.id, text:c.body.slice(0,brief?220:650)}))
  return {post:post.id, title:post.title, body:(post.body??'').slice(0,900), replies}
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
