import type {ConversationUserData} from '@devvit/reddit'
import type {MailAPI,Thread} from './mail.ts'
import {fromLink} from './mailContext.ts'

// Read only notices for this participant and installation. No internal notes,
// free-form history, other senders or user-supplied links leave this lookup.
export async function priorNotices(api:MailAPI,sub:string,current:Thread,user:ConversationUserData) {
  const member=current.participant?.name?.toLowerCase()
  if (!member || user.name?.toLowerCase()!==member || !user.banStatus?.isBanned) return []
  const ids=new Set<string>()
  for (const [key,row] of Object.entries(user.recentConvos??{})) {
    const id=row.id || key
    if (id!==current.id && /^[a-z0-9]{1,32}$/i.test(id) &&
        /\b(?:temporarily |permanently )?banned from\b/i.test(row.subject??'')) ids.add(id)
  }
  const rows=await Promise.all([...ids].slice(0,6).map(async id=>{
    try {
      const {conversation}=await api.getConversation({conversationId:id,markRead:false})
      return noticeSummary(conversation as Thread|undefined,sub,member,id,Date.parse(current.lastUserUpdate??''))
    } catch { return }
  }))
  return rows.filter(x=>!!x).sort((a,b)=>b.date.localeCompare(a.date))
}

export function citedComments(user:ConversationUserData,sub:string,notice:string,recent:{id:string;body:string;subredditName:string;authorName:string}[]=[]) {
  const normalize=(s:string)=>s.toLowerCase().replace(/[^a-z0-9]+/g,' ').trim()
  const quotes=[...notice.matchAll(/["“]([^"”\n]{24,})["”]/g)].map(m=>normalize(m[1]!))
  const ids=new Set<string>()
  for (const row of Object.values(user.recentComments??{})) {
    const id=row.permalink && fromLink(row.permalink,sub)
    if (id?.startsWith('t1_') && quotes.some(q=>q.length>=24 && normalize(row.comment??'').includes(q))) ids.add(id)
  }
  for (const row of recent) {
    if (row.subredditName.toLowerCase()===sub.toLowerCase() &&
        row.authorName.toLowerCase()===user.name?.toLowerCase() &&
        quotes.some(q=>q.length>=24 && normalize(row.body).includes(q))) ids.add(row.id)
  }
  return [...ids].slice(0,5)
}

// The account may have left the team since the notice. Use the role
// at send time when Reddit supplies it, not current membership.
export function teamMessage(m:{participatingAs?:string|undefined;author?:{isMod?:boolean|undefined}|undefined}) {
  return m.participatingAs ? m.participatingAs.toLowerCase()==='moderator' : m.author?.isMod===true
}

export function noticeSummary(t:Thread|undefined,sub:string,member:string,id:string,before:number) {
  const owners=[t?.subreddit?.displayName,t?.owner?.displayName].filter(Boolean)
  if (!t || !id || !/^[a-z0-9]+$/i.test(id) || t.id!==id || !t.isAuto || t.isInternal || t.conversationType!=='sr_user' ||
      !owners.length || owners.some(o=>o!.toLowerCase()!==sub.toLowerCase()) ||
      t.participant?.name?.toLowerCase()!==member || t.participant?.isDeleted) return
  const [first,...rest]=Object.values(t.messages).sort((a,b)=>(a.date??'').localeCompare(b.date??''))
  if (!first || !teamMessage(first) || first.isInternal || !first.date ||
      !(Date.parse(first.date)<before)) return
  const text=first.bodyMarkdown || first.body || ''
  const header=text.split(/note from the moderators:/i)[0]??''
  if (!/you have been (?:permanently |temporarily )?banned from participating in/i.test(header)) return
  const days=header.match(/\bfor (\d+) days?\b/i)?.[1]
  const duration=days ? days+'d' : /permanently banned/i.test(header) ? 'permanent' : 'ban'
  const link=header.match(/\[your (?:comment|post)\]\((https:\/\/[^\s)]+)\)/i)?.[1]
  const target=link && fromLink(link,sub)
  // A later unban doesn't tell us whether the original decision was wrong.
  const replies=rest.filter(m=>teamMessage(m) && !m.isInternal)
  const decisions=replies.map(m=>(m.bodyMarkdown||m.body||'').split('\n').filter(s=>!s.trim().startsWith('>')).join(' '))
  const confirmations=decisions.filter(text=>text
    .split(/(?<=[.!?])\s+/).some(s=>/^\s*(?:(?:hey|hi|ok|okay|thanks)[!,. ]+)?(?:we|i)(?:['’]ve| have)? (?:now |just |gone ahead and )?(?:unbanned you|lifted your ban)\b|^\s*you(?:['’]re| are| have been) (?:now )?unbanned\b/i.test(s)))
  const unban=confirmations.length>0
  const reversed=confirmations.some(text=>/\b(?:don['’]t deserve (?:a|this) ban|ban was (?:in error|a mistake))\b/i.test(text))
  // What the ban was for, as the notice itself quotes it.
  const cited=text.split('These include comments like')[1]?.split('Reasoned criticism')[0]??''
  const comments=[...cited.matchAll(/["“]([^"”\n]{4,600})["”]/g)].map(m=>m[1]!.trim()).slice(0,8)
  return {id,date:first.date.slice(0,10),duration,unban,reversed,...(target?{target}:{}),...(comments.length?{comments}:{})}
}
