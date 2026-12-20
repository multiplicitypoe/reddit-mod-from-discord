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
  // Bind the model's suggestion to the current listing and distinct authors.
  // No dependence on a wiki page when it is missing or unreadable.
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
  try {
    const page = await api.getWikiPage(subreddit,'feedback_topics')
    const model = JSON.parse(page.content)
    if (Number.isInteger(model.at) && model.at <= at && model.at > at - 21600 &&
        typeof model.topic === 'string' && /^[\p{L}\p{N}][\p{L}\p{N} ,’'()-]{2,79}$/u.test(model.topic) &&
        Array.isArray(model.ids) && model.ids.length <= 50) {
      const ids = distinct(eligible.filter(p=>model.ids.includes(p.id)))
      if (ids.length>=5) return {at:model.at, topic:model.topic, ids}
    }
  } catch { /* No verified suggestion available. */ }
  for(const [topic,subject,issue] of rules) {
    const ids = distinct(eligible.filter(p=>{
      const text = p.title+' '+(p.body??'').slice(0,320)
      return !/\b(?:guide|workaround|how to fix|solved|patch notes|finally fixed|no longer|is back up)\b/i.test(text)
        && subject.test(text) && issue.test(text)
    }))
    if (ids.length>=5) sets.push({topic,ids})
  }
  return {at,...sets.sort((a,b)=>b.ids.length-a.ids.length)[0]}
}
