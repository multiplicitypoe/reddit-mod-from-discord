import {allowed,type Thread,type Claim,type MailAPI} from './mail.ts'
import type {ConversationUserData} from '@devvit/reddit'

// These match the entire member message. No generated text, guessed links or policy decisions.
const where = /^where (?:is|can i find) (?:the )?(?:daily )?questions? (?:mega)?thread\??$/i
const missing = /^why (?:was|is) my (?:post|comment) (?:removed|hidden)\??$/i

export function intent(subject:string,body:string) {
  const title = subject.trim()
  const text = body.trim()
  if ((where.test(text) && /^(?:help|question|(?:daily )?questions? (?:mega)?thread)$/i.test(title)) ||
      (where.test(title) && /^(?:thanks[.!]?)?$/i.test(text))) return 'thread'
  if (missing.test(text) && /^(?:help|question|(?:my )?(?:post|comment)(?: removal| removed)?)$/i.test(title))
    return 'link'
  return undefined
}

type Pin = {
  id:string;subredditName:string;stickied:boolean;authorName:string;title:string;createdAt:Date
  locked:boolean;archived:boolean;removed:boolean;spam:boolean
}
type Deps = {
  api: Pick<MailAPI,'getConversation'|'reply'>
  pins:()=>Promise<Pin[]>
  claim:Claim
  withinLimit:()=>Promise<boolean>
  live:()=>Promise<boolean>
}

export function threadLink(posts:Pin[],sub:string,now:number) {
  const pins = posts.filter(p=>p.stickied && p.subredditName.toLowerCase()===sub.toLowerCase() &&
    p.authorName.toLowerCase()==='automoderator' && /^Questions Thread - [a-z]+ \d{1,2}, \d{4}$/i.test(p.title) &&
    !p.locked && !p.archived && !p.removed && !p.spam && /^t3_[a-z0-9]+$/.test(p.id) &&
    p.createdAt.getTime()<=now && p.createdAt.getTime()>now-86400000)
  if (pins.length===1) return 'https://www.reddit.com/comments/'+pins[0]!.id.slice(3)+'/'
  return undefined
}

function eligible(t:Thread,user:ConversationUserData|undefined,sub:string,id:string,event:string) {
  if (t.isAuto || !allowed(t,sub) || t.id!==id || t.state!=='New' || t.isRepliable!==true || t.numMessages!==1 ||
      !user?.name || user.name.toLowerCase()!==t.participant?.name?.toLowerCase() ||
      user.isShadowBanned || user.muteStatus?.isMuted!==false || user.banStatus?.isBanned!==false) return
  const all = Object.values(t.messages??{})
  const m = all[0]
  if (!m || all.length!==1 || m.id!==event || m.isInternal || m.author?.isMod || !m.author?.name ||
      m.author.name.toLowerCase()!==user.name.toLowerCase() || !m.date || !m.bodyMarkdown) return
  const at = Date.parse(m.date)
  if (!(at<=Date.now() && at>Date.now()-300000 && at===Date.parse(t.lastUpdated??'') &&
      at===Date.parse(t.lastUserUpdate??''))) return
  const kind = intent(t.subject??'',m.bodyMarkdown)
  if (!kind) return
  if (kind==='link' && (Object.keys(user.recentPosts??{}).length || Object.keys(user.recentComments??{}).length)) return
  return {kind,revision:JSON.stringify([m.date,t.subject,m.bodyMarkdown])}
}

// Only called on a successfully routed new member event. Never run on inbox replay.
// The manual reply path shares the last-message claim, including after a timeout.
export async function routineMail(sub:string,id:string,event:string,deps:Deps) {
  const read = async () => {
    const r=await deps.api.getConversation({conversationId:id,markRead:false})
    return r.conversation && eligible(r.conversation,r.user,sub,id,event)
  }
  try {
    const first=await read()
    if (!first) return 'skip'
    let body="Hey, could you send a link to the post or comment so we can check what happened?"
    if (first.kind==='thread') {
      const link=threadLink(await deps.pins(),sub,Date.now())
      if (!link) return 'no-pin'
      body="Hey, here's today's [Questions Thread]("+link+"). You can ask there as a comment."
    }
    if (!await deps.live()) return 'preview-'+first.kind
    if (!await deps.withinLimit()) return 'limit'
    if ((await read())?.revision!==first.revision) return 'changed'
    if (!await deps.claim('mail-reply:'+id+':'+event)) return 'claimed'
    const result=await deps.api.reply({conversationId:id,body,isAuthorHidden:true,isInternal:false})
    return result.conversation?.id===id ? 'sent' : 'unconfirmed'
  } catch {
    // Never expose a mail error or ask Reddit to redeliver an ambiguous write.
    return 'unconfirmed'
  }
}
