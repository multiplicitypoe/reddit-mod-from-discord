import {reddit} from '@devvit/web/server'

// A small set of recurring experiences we can identify without model output.
// A subject by itself is insufficient. Avoid ordinary guides and patch notes.
const rules: [string,RegExp,RegExp][] = [
  ['Server instability and disconnects', /\b(?:servers?|latency|packet loss|ping|eu|discon+ect\w*)\b/i,
    /\b(?:discon+ect\w*|stutter\w*|died|dying|lag\w*|unplayable|down|unstable|broken|trash|fucked|timeouts?|freez\w*|fix|piss\w*|spikes?)\b/i],
  ['Campaign repetition on new characters', /\b(?:campaign|acts?|story)\b/i,
    /\b(?:skip(?:ping)?|replay\w*|too long|too slow|tedious|repetitive|sick of|burnt out|chore)\b/i],
  ['Game crashes', /\b(?:client|game|desktop|launch|loading|crash\w*)\b/i,
    /\b(?:crashes|crashing|crashed|crash to desktop|hard locks|freezes on launch)\b/i],
  ['Frustration with trading', /\b(?:trading|trade|marketplace)\b/i,
    /\b(?:broken|unusable|unresponsive|unavailable|not working|price fix\w*|offline|no one responds|never respond\w*)\b/i],
  ['Disappointing drops', /\b(?:loot|drops?|rewards?)\b/i,
    /\b(?:nothing|unrewarding|too little|no loot|no drops|too rare|not rewarding|underwhelming|nerfed)\b/i],
]

export async function topicCheck(subreddit: string, api = reddit) {
  const posts = await api.getTopPosts({subredditName:subreddit,timeframe:'day',limit:50,pageSize:50}).get(50)
  const eligible = posts.filter(p => p.subredditName.toLowerCase() === subreddit.toLowerCase() &&
    p.authorId && p.authorName !== '[deleted]' && !p.stickied && !p.distinguishedBy && !p.locked &&
    !p.nsfw && !p.removed && !p.removedByCategory && !p.spam && !['[deleted]','[removed]'].includes(p.body ?? ''))
  const at = Math.floor(Date.now()/1000)
  const sets: {topic:string;ids:string[]}[] = []
  const distinct = (subset:typeof eligible) => {
    const authors = new Set<string>()
    return subset.filter(p=>{
      if (!p.authorId || authors.has(p.authorId)) return false
      authors.add(p.authorId)
      return true
    }).map(p=>p.id)
  }
  for(const [topic,subject,issue] of rules) {
    const ids = distinct(eligible.filter(p=>{
      const text = p.title+' '+(p.body??'').slice(0,320)
      return !/\b(?:guide|workaround|how to fix|solved|patch notes|finally fixed|no longer|is back up)\b/i.test(text)
        && subject.test(text) && issue.test(text)
    }))
    if (ids.length>=5) sets.push({topic,ids})
  }
  const match=sets.sort((a,b)=>b.ids.length-a.ids.length)[0]
  if (match) return {at,...match}
  // Only expose an author number local to this listing. No account names,
  // reporting data or moderation history leave the app for classification.
  const authors=new Map<string,number>()
  const candidates=eligible.slice(0,50).map(post=>{
    const id=post.authorId!
    if (!authors.has(id)) authors.set(id,authors.size+1)
    return {id:post.id, author:authors.get(id)!, text:(post.title.slice(0,180)+' '+(post.body??'').slice(0,240)).trim()}
  })
  return {at,candidates,ids:undefined,topic:undefined}
}
