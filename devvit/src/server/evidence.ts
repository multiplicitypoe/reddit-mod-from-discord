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
