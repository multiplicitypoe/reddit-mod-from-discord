import {mailContext, type Lookup} from './mailContext.ts'
import type {ConversationData, RedditClient} from '@devvit/reddit'

type Mail = Pick<RedditClient['modMail'], 'getConversations' | 'getConversation' | 'reply'>
export type Claim = (key: string) => Promise<boolean>
export type MailAPI = Mail
// The SDK currently spreads the wire object, which uses owner rather than subreddit.
export type Thread = ConversationData & {owner?: {displayName?: string}; isRepliable?: boolean}

export function allowed(t: Thread, sub: string) {
  const owners = [t.subreddit?.displayName, t.owner?.displayName].filter(Boolean)
  return t.conversationType === 'sr_user' && owners.length && owners.every(o => o!.toLowerCase() === sub.toLowerCase()) &&
    t.id && /^[a-z0-9]+$/i.test(t.id) && !t.isInternal && !t.isAuto &&
    t.participant?.name && !t.participant.isDeleted && t.lastUserUpdate &&
    ['New','InProgress','Appeals'].includes(t.state ?? '')
}

export class MailError extends Error {}

// Return only the fields the caller needs. Never log a subject, body or raw API error.
export async function mailAction(api: Mail, op: string, a: Record<string, unknown>, sub: string, lookup: Lookup, claim?: Claim) {
  if (op === 'mailList') {
    const state = a.appeals === true ? 'appeals' : 'all'
    const {conversations} = await api.getConversations({subreddits: [sub], state, sort: 'user', limit: 50})
    const items = Object.values(conversations).filter(t => allowed(t, sub))
      .sort((a,b) => (b.lastUserUpdate ?? '').localeCompare(a.lastUserUpdate ?? ''))
      .slice(0, 25).map(t => ({id:t.id, subject:t.subject?.slice(0, 100), updated:t.lastUserUpdate}))
    return {items}
  }
  const id = a.id
  if (typeof id !== 'string' || !/^[a-z0-9]{1,32}$/i.test(id)) throw new MailError()
  const result = await api.getConversation({conversationId:id, markRead:false})
  const t: Thread | undefined = result.conversation
  if (!t || t.id !== id) throw new MailError('thread not found')
  // participantSubreddit can be an empty protobuf wrapper on member threads.
  // Check the conversation type and the owning subreddit on the thread itself.
  if (!allowed(t, sub)) throw new MailError('unavailable thread')
  const all = Object.values(t.messages).sort((a,b) => (a.date ?? '').localeCompare(b.date ?? ''))
  const latest = all.at(-1)
  const revision = [t.lastUpdated, t.numMessages, latest?.id].join('/')
  const canReply = !result.user?.muteStatus?.isMuted && t.isRepliable === true && !!t.lastUpdated && !!latest?.id &&
    !!t.numMessages && all.length === t.numMessages && !latest.isInternal &&
    !latest.author?.isMod && latest.author?.name?.toLowerCase() === t.participant?.name?.toLowerCase()
  const sender = t.participant!.name!
  const last = all.findLast(m => !m.isInternal && !m.author?.isMod &&
      m.author?.name?.toLowerCase() === sender.toLowerCase())
  const context = last && t.state !== 'Appeals'
      ? await mailContext(lookup, sub, sender, t.subject ?? '', last.bodyMarkdown || last.body || '', result.user)
      : []
  const checked = context.filter(item => item.linked).map(item => item.id + ':' + item.status)
  const current = checked.length ? revision + '/' + checked.join(',') : revision
  if (op === 'mailOpen') {
    const visible = all.filter(m => !m.isInternal)
    const end = a.before ?? visible.length
    if (typeof end !== 'number' || !Number.isInteger(end) || end < 0 || end > visible.length) throw new MailError()
    const start = Math.max(0, end-6)
    const messages = visible.slice(start,end).map(m => ({
      mod: !!m.author?.isMod, date:m.date, text:m.bodyMarkdown || m.body || ''
    }))
    return {id,subject:t.subject,member:sender,revision:current,canReply,messages,context,...(start ? {before:start} : {}),
      single:all.length === 1 && t.state !== 'Appeals'}
  }
  if (op !== 'mailReply' || !canReply || !claim || current !== a.revision ||
      typeof a.body !== 'string' || !a.body.trim() || a.body.length > 1800) throw new MailError()
  // Two moderators may submit against the same last message. Keep the claim on timeout.
  if (!await claim('mail-reply:' + id + ':' + latest.id)) throw new MailError()
  const sent = await api.reply({conversationId:id, body:a.body.trim(), isAuthorHidden:true, isInternal:false})
  if (sent.conversation?.id !== id) throw new Error('Unconfirmed reply')
  return {sent:true}
}

// Recover a missed trigger without sending inbox content or account data
// to the background poll. Opening a card still requires a linked mail mod.
export async function mailSignals(api: Mail, sub: string, now = Date.now()) {
  const items: {cid:string; event:string; at:number; answered:boolean}[] = []
  for (const state of ['all','appeals'] as const) {
    const {conversations} = await api.getConversations({subreddits:[sub],state,sort:'user',limit:25})
    for (const t of Object.values(conversations)) {
      if (!allowed(t,sub) || !t.id || items.some(x=>x.cid===t.id)) continue
      const at = Date.parse(t.lastUserUpdate ?? '')
      if (!(at <= now && at > now-3600000)) continue
      // Skip incomplete listings. The event route still covers a fresh
      // thread in that case. Never mark it read or include internal notes.
      const messages = Object.values(t.messages ?? {})
      const member = messages.find(m => !m.isInternal && !m.author?.isMod &&
        m.author?.name?.toLowerCase()===t.participant?.name?.toLowerCase() && Date.parse(m.date??'')===at)
      if (!member?.id || !/^[a-z0-9]{1,32}$/i.test(member.id)) continue
      const answered = messages.some(m=>m.author?.isMod && !m.isInternal && Date.parse(m.date??'')>at)
      if (!answered && Date.parse(t.lastUpdated??'') !== at) continue
      items.push({cid:t.id,event:member.id,at,answered})
    }
  }
  return {items}
}
