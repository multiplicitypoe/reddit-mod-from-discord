import {contributions,example,formAnswers,isApplication} from './application.ts'
import {priorNotices,citedComments,noticeSummary,teamMessage} from './appealHistory.ts'
import {createHash} from 'node:crypto'
import type {PostLike,CommentLike,RedditLike} from './rpc.ts'
import {accountQuestion,accountRules,postDigest, canRestore, canRestoreComment, mailContext, recentItems, visibilitySample, type Lookup} from './mailContext.ts'
import type {ConversationData, ConversationUserData, RedditClient} from '@devvit/reddit'

export const appealCommunities: readonly string[] = ['pathofexile','pathofexile2']

type Mail = Pick<RedditClient['modMail'], 'getConversations' | 'getConversation' | 'reply' | 'archiveConversation'> & Partial<Pick<RedditClient['modMail'],'unarchiveConversation'>>
export type Claim = ((key: string) => Promise<boolean>) & {
  generation?: (key:string) => Promise<string>
  rotate?: (key:string) => Promise<void>
}
export type MailAPI = Mail
// The SDK currently spreads the wire object, which uses owner rather than subreddit.
export type Thread = ConversationData & {owner?: {displayName?: string}; isRepliable?: boolean}

// Only walk upward from a reply already verified in the current sample.
// An incomplete exchange can be inspected by a moderator, never used for a denial.
async function replyContext(reddit: RedditLike, reply: CommentLike) {
  const postId=reply.postId
  if (!/^t3_[a-z0-9]+$/.test(postId)) return null
  const post=await reddit.getPostById(postId as `t3_${string}`)
  const unavailable=/^\s*\[(?:deleted|removed)\]/i
  if (post.id!==postId || post.subredditName!==reply.subredditName || post.removed ||
      post.removedByCategory || post.spam || post.nsfw || !post.title ||
      unavailable.test(post.title) || unavailable.test(post.body||'') ||
      (post.body||'').length>3000 || post.edited) return null
  const parents=[]
  const seen=new Set([reply.id])
  let parent=reply.parentId
  while (parent!==postId) {
    if (!/^t1_[a-z0-9]+$/.test(parent) || seen.has(parent) || parents.length>=3) return null
    seen.add(parent)
    const c=await reddit.getCommentById(parent as `t1_${string}`)
    if (c.id!==parent || c.postId!==postId || c.subredditName!==reply.subredditName ||
        c.spam || c.removed || c.bannedAtUtc || c.edited || !c.body?.trim() ||
        unavailable.test(c.body) || c.body.length>1500) return null
    parents.unshift({byMember:c.authorName.toLowerCase()===reply.authorName.toLowerCase(),text:c.body})
    parent=c.parentId
  }
  return {title:post.title,text:post.body||'',parents}
}

// Reddit keeps the automatic flag on a notice even after the member replies.
// Require the actual public participant message, including on the inbox poll.
function hasParticipantReply(t: Thread) {
  const at = Date.parse(t.lastUserUpdate ?? '')
  const sender = t.participant?.name?.toLowerCase()
  return !!sender && Number.isFinite(at) && (t.numMessages ?? 0) >= 2 &&
    Object.values(t.messages ?? {}).some(m => !!m.id && !m.isInternal && !m.author?.isMod &&
      m.author?.name?.toLowerCase() === sender && Date.parse(m.date ?? '') === at)
}

// The current SDK maps Reddit's application state (6) to undefined.
// Do not treat an arbitrary missing state as open mail.
function applicationInbox(t:Thread) {
  if (t.state!==undefined || !isApplication(t.subject) || !t.isRepliable || t.isAuto) return false
  const first=Object.values(t.messages??{}).sort((a,b)=>(a.date??'').localeCompare(b.date??''))[0]
  return first?.id && !first.isInternal && !first.author?.isMod && first.author?.name &&
    first.author.name.toLowerCase()===t.participant?.name?.toLowerCase() &&
    formAnswers(first.bodyMarkdown||first.body||'')
}

export function allowed(t: Thread, sub: string, readArchive = false) {
  const owners = [t.subreddit?.displayName, t.owner?.displayName].filter(Boolean)
  return t.conversationType === 'sr_user' && owners.length && owners.every(o => o!.toLowerCase() === sub.toLowerCase()) &&
    t.id && /^[a-z0-9]+$/i.test(t.id) && !t.isInternal && (!t.isAuto || hasParticipantReply(t)) &&
    t.participant?.name && !t.participant.isDeleted && t.lastUserUpdate &&
    (['New','InProgress','Appeals'].includes(t.state ?? '') || applicationInbox(t) || (readArchive && t.state === 'Archived'))
}

export class MailError extends Error {}

// Return only the fields the caller needs. Never log a subject, body or raw API error.
async function appealInfo(reddit:RedditLike|undefined, sub:string, sender:string, data?:ConversationUserData) {
  if (data?.name && data.name.toLowerCase()!==sender.toLowerCase()) return {}
  const ban=data?.banStatus
  const history:{action:string;date:string}[]=[]
  if (reddit) {
    for (const type of ['banuser','unbanuser'] as const) {
      try {
        const rows=await reddit.getModerationLog({subredditName:sub,type,limit:100,pageSize:100}).get(100)
        for (const row of rows) {
          if (row.type!==type || !row.target || !(data?.id ? row.target.id===data.id :
               row.target.author?.toLowerCase()===sender.toLowerCase())) continue
          history.push({action:type,date:row.createdAt.toISOString().slice(0,10)})
        }
      } catch { /* A missing log is not evidence of an unban. */ }
    }
  }
  return {appealInfo:{banned:ban?.isBanned,permanent:ban?.isPermanent,until:ban?.endDate,
    reason:ban?.reason?.slice(0,160),muted:data?.muteStatus?.isMuted,
    history:history.sort((a,b)=>b.date.localeCompare(a.date)).slice(0,4)}}
}

// A member can start a second thread about a ban. Never infer what was in the
// original notice from their description, or expose the text of internal notes.
export async function findBanNotice(api: Mail, sub: string, thread: Thread, data?: ConversationUserData) {
  const ban=data?.banStatus
  const member=thread.participant?.name?.toLowerCase()
  if (!member || !data?.name || data.name.toLowerCase()!==member || !ban?.isBanned) return
  const latest=Date.parse(thread.lastUserUpdate??'')
  const candidates=Object.values(data.recentConvos??{}).filter(row=>
    row.id!==thread.id && /^[a-z0-9]{1,32}$/i.test(row.id??'') &&
    /\b(?:temporarily|permanently) banned from\b/i.test(row.subject??''))
    .sort((a,b)=>Date.parse(b.date??'')-Date.parse(a.date??''))
  const id=candidates[0]?.id
  if (!id || !Number.isFinite(latest)) return
  try {
    const {conversation}=await api.getConversation({conversationId:id,markRead:false})
    const t=conversation as Thread|undefined
    const owners=[t?.subreddit?.displayName,t?.owner?.displayName].filter(Boolean)
    if (!t || t.id!==id || t.isAuto!==true || t.isInternal || t.conversationType!=='sr_user' ||
        !owners.length || !owners.every(o=>o!.toLowerCase()===sub.toLowerCase()) ||
        t.participant?.name?.toLowerCase()!==member || t.participant?.isDeleted) return
    const first=Object.values(t.messages).sort((a,b)=>Date.parse(a.date??'')-Date.parse(b.date??''))[0]
    if (!first?.author?.isMod || first.isInternal) return
    const stamp=Date.parse(first.date??'')
    if (!Number.isFinite(stamp) || stamp>latest || latest-stamp>30*86400_000) return
    const body=first.bodyMarkdown || first.body || ''
    if (!/you have been (?:permanently )?banned from participating in/i.test(body)) return
    const days=Number(body.match(/\bfor (\d+) days?\b/i)?.[1])
    const until=Date.parse(ban.endDate??'')
    if (!days || !Number.isFinite(until) || ban.isPermanent || Math.abs(stamp+days*86400_000-until)>60000) return
    const note=body.split(/note from the moderators:\s*/i)[1]?.trim()??''
    // Only classify the heading of the sent note, never quoted member text.
    const header=note.split(/\n/)[0]??''
    const conduct=/\b(?:be kind and harassment|harassment and be kind|be kind|harassment) rule\b/i.test(header)
    return {id,days,conduct,examples:conduct && /include comments like|examples of (?:your|the)/i.test(note)}
  } catch { return }
}

// Bind the control to a particular ban, even if a replacement ban has the
// same duration. Keep the ban note and the lookup target inside Reddit.
async function activeBan(reddit: RedditLike, sub:string, sender:string) {
  const rows=await reddit.getBannedUsers({subredditName:sub,username:sender,limit:2}).get(2)
  if (!rows.length) return
  const row=rows[0]!
  if (rows.length!==1 || row.username.toLowerCase()!==sender.toLowerCase() ||
      !Number.isFinite(row.date?.getTime())) throw new MailError('cannot verify ban')
  return row
}

async function banKey(reddit:RedditLike,sub:string,sender:string,user?:ConversationUserData) {
  const ban=user?.banStatus
  if (user?.name?.toLowerCase()!==sender.toLowerCase() || !ban?.isBanned ||
      user.muteStatus?.isMuted!==false) return
  const row=await activeBan(reddit,sub,sender)
  if (!row) return
  return createHash('sha256').update(JSON.stringify([sub.toLowerCase(),sender.toLowerCase(),
    row.date.toISOString(),row.note,ban.isPermanent,ban.endDate,ban.reason])).digest('hex').slice(0,24)
}

export async function mailAction(api: Mail, op: string, a: Record<string, unknown>, sub: string, lookup: Lookup, claim?: Claim, risk?:(p:PostLike)=>Promise<{duplicate:boolean;frequent:boolean}>, reddit?:RedditLike) {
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
  const {conversation,user:initialUser} = await api.getConversation({conversationId:id, markRead:false})
  const t:Thread|undefined=conversation
  if (!t || t.id !== id) throw new MailError('thread not found')
  // participantSubreddit can be an empty protobuf wrapper on member threads.
  // Check the conversation type and the owning subreddit on the thread itself.
  if (op==='mailOpen' && typeof a.noticeFor==='string') {
    const notice=noticeSummary(t,sub,a.noticeFor.toLowerCase(),id,Date.now())
    if (!notice) throw new MailError('unavailable notice')
    return {notice}
  }
  if (!allowed(t, sub, op==='mailOpen' || op==='mailReopen')) throw new MailError('unavailable thread')
  const all = Object.values(t.messages).sort((a,b) => (a.date ?? '').localeCompare(b.date ?? ''))
  const latest = all.at(-1)
  // A private note changes the revision but never answers the participant.
  const visibleTail=all.findLast(m=>!m.isInternal)
  const revision = [t.lastUpdated, t.numMessages, visibleTail?.id, ...(latest?.isInternal ? ['note:'+latest.id] : [])].join('/')
  const canReply = t.state!=='Archived' && !initialUser?.muteStatus?.isMuted && t.isRepliable === true && !!t.lastUpdated && !!latest?.id &&
    !!t.numMessages && all.length === t.numMessages && !!visibleTail?.id &&
    !visibleTail.author?.isMod && visibleTail.author?.name?.toLowerCase() === t.participant?.name?.toLowerCase()
  const sender = t.participant!.name!
  const last = all.findLast(m => !m.isInternal && !m.author?.isMod &&
      m.author?.name?.toLowerCase() === sender.toLowerCase())
  const canArchive = t.state!=='Archived' && !!t.lastUpdated && !!latest?.id && !!last?.id &&
    visibleTail?.author?.isMod===true && t.numMessages===all.length
  const application=isApplication(t.subject)
  const context = last && !application && !t.isAuto && t.state !== 'Appeals'
      ? await mailContext(lookup, sub, sender, t.subject ?? '', last.bodyMarkdown || last.body || '', initialUser, reddit)
      : []
  const checked = context.map(item => item.id + ':' + item.status + ':' +
    createHash('sha256').update(JSON.stringify(item)).digest('hex').slice(0,20))
  // Closing without a reply leaves the last message ID unchanged. Opening a
  // new session must invalidate old forms without clearing a prior send claim.
  const generationKey='mail-session:'+id+':'+latest?.id
  const generation=await claim?.generation?.(generationKey) || ''
  const session=generation ? ':session:'+generation : ''
  const current=(checked.length ? revision + '/' + checked.join(',') : revision)
    +(generation ? '/session:'+generation : '')
  const turn=id+':'+latest?.id+session
  if (op==='mailReopen') {
    if (!claim?.rotate || !api.unarchiveConversation || t.state!=='Archived' ||
        !last?.id || !latest?.id || !t.lastUpdated || all.length!==t.numMessages ||
        current!==a.revision || a.event!==last.id || a.body!==undefined ||
        a.note!==undefined || a.post!==undefined || a.close!==undefined || a.banKey!==undefined ||
        !await claim('mail-reopen:'+turn)) throw new MailError()
    const before=(await api.getConversation({conversationId:id,markRead:false})).conversation as Thread|undefined
    if (!before || !allowed(before,sub,true) || before.state!=='Archived' || before.id!==id ||
        before.lastUpdated!==t.lastUpdated || before.lastUserUpdate!==t.lastUserUpdate ||
        before.numMessages!==all.length || before.participant?.name!==sender) throw new MailError()
    await claim.rotate(generationKey)
    const result=await api.unarchiveConversation(id)
    return {reopened:result.conversation?.id===id && !!allowed(result.conversation,sub)}
  }
  if (a.application===true) {
    if (!application || !canReply || !reddit || t.isAuto || t.state==='Appeals' ||
        !appealCommunities.includes(sub.toLowerCase()) || a.revision!==current ||
        last!==all[0] || !last?.id || !formAnswers(last.bodyMarkdown || last.body || '') ||
        (initialUser?.name && initialUser.name.toLowerCase()!==sender.toLowerCase())) throw new MailError()
    if (op==='mailOpen') {
      if (typeof a.example==='string') return {example:await example(reddit,sender,appealCommunities,a.example)}
      const result=await contributions(reddit,sender,appealCommunities)
      if (Object.keys(initialUser?.recentComments??{}).length || Object.keys(initialUser?.recentPosts??{}).length) {
        if (!result.activity.some(g=>g.comments || g.posts)) result.limited=true
      }
      return {activityReview:result}
    }
    // Automatic notes are restricted to a fresh form, before any other action.
    // The normal note path below rechecks the revision and claims the turn.
    const age=Date.now()-Date.parse(last.date??'')
    if (op!=='mailNote' || a.close!==false || all.length!==1 || !(age>=0 && age<3600000) ||
        a.event!==last.id || typeof a.note!=='string' || !/^[🔴🟡🟢🔵] Application · /u.test(a.note) ||
        a.note.length>800) throw new MailError()
  }
  const appeal = !application && (t.state==='Appeals' || initialUser?.banStatus?.isBanned===true || /\b(?:ban(?:ned|s)?|unban(?:ned)?|muted)\b/i.test(t.subject+' '+(last?.bodyMarkdown||last?.body||'')))
  if (op === 'mailOpen') {
    // A moderator reviewing a permanent ban can check subsequent
    // conduct. The caller can never supply the account or the cutoff.
    if (a.conduct===true) {
      if (!canReply || a.revision!==current || !reddit?.getCommentsByUser ||
          !initialUser?.banStatus?.isPermanent || !initialUser.banStatus.isBanned ||
          initialUser.name?.toLowerCase()!==sender.toLowerCase() ||
          !appealCommunities.includes(sub.toLowerCase()) ||
          !a.banKey || a.banKey!==await banKey(reddit,sub,sender,initialUser)) throw new MailError()
      const row=await activeBan(reddit,sub,sender)
      if (!row) throw new MailError()
      const since=row.date
      const eligible=new Date(since)
      eligible.setUTCFullYear(since.getUTCFullYear()+1)
      // The second half of the wait is reviewable. This grants no write permission.
      if (Date.now() <= (since.getTime()+eligible.getTime())/2) throw new MailError()
      const sample=await reddit.getCommentsByUser({username:sender,sort:'new',limit:200,pageSize:100}).get(200)
      const seen=new Set<string>()
      const comments=[]
      let cited: CommentLike|undefined
      for (const c of sample) {
        if (c.authorName?.toLowerCase()!==sender.toLowerCase() ||
            !c.subredditName || appealCommunities.includes(c.subredditName.toLowerCase()) ||
            !(c.createdAt>since) || c.removed || c.spam || c.bannedAtUtc ||
            !c.body?.trim() || /^\s*\[(?:removed|deleted)\]/i.test(c.body) ||
            !/^t1_[a-z0-9]+$/.test(c.id) || seen.has(c.id)) continue
        seen.add(c.id)
        const path=/^t3_[a-z0-9]+$/.test(c.postId) ? '/comments/'+c.postId.slice(3)+'/_/'+c.id.slice(3)+'/' : null
        if (path && path===a.cite) cited=c
        comments.push({path,date:c.createdAt.toISOString().slice(0,10),body:c.body.slice(0,1200),cut:c.body.length>1200})
        if (comments.length===50) break
      }
      if (a.cite!==undefined) {
        const selected=comments.find(c=>c.path && c.path===a.cite)
        if (!selected || !cited || cited.edited || selected.cut) throw new MailError()
        const context=await replyContext(reddit,cited)
        return {id,revision:current,selected,context}
      }
      return {id, revision:current, since:since.toISOString().slice(0,10), comments}
    }
    const visible = all.filter(m => !m.isInternal)
    const request=visible.filter(m=>!m.author?.isMod && m.author?.name?.toLowerCase()===sender.toLowerCase())
      .map(m=>m.bodyMarkdown || m.body || '').join('\n')
    const sample=a.before===undefined && !t.isAuto
      ? visibilitySample(sub,sender,(t.subject??'')+'\n'+request,initialUser) : []
    const recentOwn=a.before===undefined && !t.isAuto && !application ? recentItems(sub,sender,initialUser) : []
    let filters:string[]|undefined
    if (!application && a.before===undefined && !t.isAuto && reddit && accountQuestion((t.subject??'')+' '+request)) {
      try {
        const wiki=await reddit.getWikiPage(sub,'config/automoderator')
        if (wiki.content) filters=accountRules(wiki.content,sender)
      } catch { /* Leave the check unknown, never infer a clear. */ }
    }
    const examples:Record<string,string>={}
    if (filters?.length) {
      const recent=sample.filter(x=>x.id.startsWith('t1_')).sort((x,y)=>y.id.length-x.id.length || y.id.localeCompare(x.id)).slice(0,3)
      await Promise.all(recent.map(async x=>{
        try {
          const c=await lookup(x.id)
          if (c.id===x.id && c.subredditName.toLowerCase()===sub.toLowerCase() &&
              c.authorName.toLowerCase()===sender.toLowerCase() && c.body)
            examples[x.id]=c.body.slice(0,160)
        } catch { /* Link only. */ }
      }))
    }
    const end = a.before ?? visible.length
    if (typeof end !== 'number' || !Number.isInteger(end) || end < 0 || end > visible.length) throw new MailError()
    const start = Math.max(0, end-6)
    const messages = visible.slice(start,end).map(m => ({
      mod: teamMessage(m), date:m.date,
      ...(teamMessage(m) && m.author && !m.author.isDeleted && /^[a-z0-9_-]{1,32}$/i.test(m.author.name??'') ? {moderator:m.author.name}:{}), text:m.bodyMarkdown || m.body || ''
    }))
    if (a.history===true && canReply && initialUser?.banStatus?.isBanned &&
        initialUser.name?.toLowerCase()===sender.toLowerCase()) {
      const first=visible[0]
      const text=t.isAuto && first && teamMessage(first) ? first.bodyMarkdown || first.body || '' : ''
      let recent:CommentLike[]=[]
      if (reddit?.getCommentsByUser && text.includes('"')) {
        try { recent=await reddit.getCommentsByUser({username:sender,sort:'new',limit:100,pageSize:100}).get(100) }
        catch { /* use the modmail sample */ }
      }
      return {id,revision:current,prior:await priorNotices(api,sub,t,initialUser),
              cited:citedComments(initialUser,sub,text,recent)}
    }
    const status = appeal && a.before===undefined ? await appealInfo(reddit,sub,sender,initialUser) : {}
    const notice = appeal && a.before===undefined ? await findBanNotice(api,sub,t,initialUser) : undefined
    let key
    if (appeal && reddit && canReply && a.before===undefined) {
      try { key=await banKey(reddit,sub,sender,initialUser) }
      catch { /* A failed lookup must not block ordinary replies. */ }
    }
    return {id,subject:t.subject,member:sender,...(latest?.isInternal?{privateUpdate:true}:{}),
      ...(filters ? {accountRules:filters} : {}), ...(Object.keys(examples).length ? {examples} : {}),...(sample.length?{visibilitySample:sample}:{}),...(recentOwn.length?{recent:recentOwn}:{}),...(key ? {banKey:key} : {}),...(notice ? {banNotice:notice} : {}),revision:current,canReply,messages,context,...status,...(start ? {before:start} : {}),
      ...(canArchive ? {canArchive:true} : {}),
      ...(canArchive && !initialUser?.muteStatus?.isMuted && t.isRepliable ? {canFollowup:true} : {}),lastMemberId:last?.id, archived:t.state==='Archived',
      single:all.length === 1 && t.state !== 'Appeals'}
  }
  if (op==='mailNote') {
    // A moderator may continue discussing an open thread after a team reply.
    // This never grants public reply, restore or archive rights.
    if ((!canReply && !(canArchive && a.close===false)) || !claim || a.revision!==current || typeof a.close!=='boolean' ||
        a.body!==undefined || a.post!==undefined || a.banKey!==undefined ||
        typeof a.note!=='string' || !a.note.trim() || a.note.length>10000) throw new MailError()
    if (!await claim('mail-reply:'+turn)) throw new MailError()
    const note=a.note.trim()
    const memberUpdate=t.lastUserUpdate
    const read=async()=> (await api.getConversation({conversationId:id,markRead:false})).conversation as Thread|undefined
    const before=await read()
    if (!before || before.id!==id || !allowed(before,sub) || before.lastUpdated!==t.lastUpdated ||
        before.numMessages!==all.length || before.lastUserUpdate!==t.lastUserUpdate) throw new MailError()
    // This operation has no path to a member-visible reply or account note.
    const saved=await api.reply({conversationId:id,body:note,isAuthorHidden:false,isInternal:true})
    const after=await read()
    if (saved.conversation?.id!==id || !after || after.id!==id || !allowed(after,sub,true))
      throw new MailError('check private note')
    const added=Object.values(after.messages).filter(m=>m.id && !all.some(old=>old.id===m.id))
    const ours=added.find(m=>m.isInternal && (m.bodyMarkdown||m.body||'').trim()===note)
    if (!ours) throw new MailError('private note unconfirmed')
    const result={noted:true,closed:false}
    if (!a.close || added.length!==1 || after.lastUserUpdate!==memberUpdate ||
        after.numMessages!==all.length+1 || after.state==='Archived') return result
    try {
      const archived=await api.archiveConversation(id)
      result.closed=archived.conversation?.id===id && archived.conversation.state==='Archived'
    } catch { /* Never resend a saved note. */ }
    return result
  }
  if (typeof a.body==='string' && /\b(?:ban[ -]?eva(?:sion|d\w*)|evad\w* (?:a |the |your )?ban|shadow[ -]?ban\w*|linked accounts?|device (?:id|fingerprint)|high[ -]confidence (?:match|flag))\b/i.test(a.body))
    throw new MailError('remove private account signals from the reply')
  const lift=op==='mailUnban'
  if (lift || op === 'mailResolve') {
    if (lift && (!canReply || !appeal || !reddit || !a.close || a.post!==undefined ||
        typeof a.body!=='string' || !a.banKey || (a.note!==undefined &&
          (typeof a.note!=='string' || a.note.length>220)))) throw new MailError()
    const threadNote=a.threadNote
    if (threadNote!==undefined && (!appeal || !reddit || !a.banKey || !a.close || a.post!==undefined ||
        a.note!==undefined || typeof a.body!=='string' || typeof threadNote!=='string' ||
        !threadNote.trim() || threadNote.length>1000 || threadNote.trim()===a.body.trim())) throw new MailError()
    if (!lift && ((a.banKey!==undefined && !threadNote) || a.note!==undefined)) throw new MailError()
    const archiveAfterReply = canArchive && a.close===true && a.body===undefined && a.post===undefined
    // Only a pre-write snapshot mismatch is retryable. No turn has been
    // claimed yet. The client must independently recover the exact revision.
    if (a.post !== undefined && !lift && current !== a.revision)
      throw new MailError('approval preflight conflict')
    if ((!canReply && !archiveAfterReply) || current !== a.revision || !claim || typeof a.close !== 'boolean' ||
        (a.body !== undefined && (typeof a.body!=='string' || !a.body.trim() || a.body.length>1800)) ||
        (!a.close && (a.body!==undefined || !a.post))) throw new MailError()
    let post:PostLike|CommentLike|undefined
    if (a.post!==undefined) {
      if (typeof a.post!=='string' || context.length!==1 || context[0]?.id!==a.post ||
          !context[0].restorable || !risk) throw new MailError('approval target unavailable')
      const item=await lookup(a.post)
      if (item.id!==a.post || item.authorName.toLowerCase()!==sender.toLowerCase() ||
          item.subredditName.toLowerCase()!==sub.toLowerCase()) throw new MailError()
      if ('title' in item) {
        if (!canRestore(item) || (context[0].contentHash && postDigest(item)!==context[0].contentHash) || item.title!==context[0].label ||
            (item.body??'').slice(0,1300)!==(context[0].excerpt??'')) throw new MailError('approval preflight conflict')
        const other=await risk(item)
        if (other.duplicate || other.frequent) throw new MailError('check for another copy before approving')
      } else {
        if (!reddit || !context[0].linked || !canRestoreComment(item) || item.body!==context[0].label ||
            item.permalink!==context[0].path) throw new MailError()
        const actions=await reddit.getModerationLog({subredditName:sub,limit:100,pageSize:100}).get(100)
        const decision=actions.find(x=>x.target?.id===item.id &&
          ['removecomment','spamcomment','approvecomment'].includes(x.type))
        if (decision && (decision.type!=='removecomment' || decision.moderatorName.toLowerCase()!=='automoderator'))
          throw new MailError('another decision was made')
      }
      post=item
    }
    if ((lift || threadNote) && (await banKey(reddit!,sub,sender,initialUser))!==a.banKey)
      throw new MailError('ban changed')
    const key='mail-reply:'+turn
    if (!await claim(a.close ? key : 'mail-approve:'+turn)) throw new MailError('turn already claimed')
    if (post) {
      if (a.close && !await claim('mail-approve:'+turn)) throw new MailError('turn already claimed')
      if ('title' in post) {
        const fresh=await lookup(post.id)
        if (!('title' in fresh) || fresh.id!==post.id || fresh.authorName!==post.authorName ||
            fresh.subredditName!==post.subredditName || !canRestore(fresh) || postDigest(post)!==postDigest(fresh))
          throw new MailError('post changed')
        post=fresh
      }
      await post.approve()
      const updated=await lookup(post.id)
      if (!updated.approved || updated.removed || updated.spam) return {approved:false,sent:false,closed:false}
    }
    const result={approved:!!post,sent:false,closed:false, ...(lift ? {unbanned:false,noted:false} : {})}
    if (!a.close) return result
    const read = () => api.getConversation({conversationId:id,markRead:false})
    const check=await read()
    let live=check.conversation as Thread|undefined
    if (!live || live.id!==id || !allowed(live,sub) || live.lastUpdated!==t.lastUpdated || live.numMessages!==t.numMessages ||
        live.lastUserUpdate!==t.lastUserUpdate) return result
    if (threadNote && !lift && (await banKey(reddit!,sub,sender,check.user))!==a.banKey) return result
    if (lift) {
      if (!live.isRepliable || live.participant?.name!==sender || !await claim('mail-unban:'+a.banKey)) return result
      // Recheck the same ban after claiming both the conversation and ban.
      const active=await banKey(reddit!,sub,sender,check.user)
      if (active!==a.banKey) return result
      await reddit!.unbanUser(sender,sub)
      if (await activeBan(reddit!,sub,sender)) return result
      result.unbanned=true
      const note=typeof a.note==='string' ? a.note.trim() : ''
      if (note) {
        try {
          const saved=await reddit!.addModNote({subreddit:sub,user:sender,note:note+' (u/'+String(a.actingMod).trim().replace(/^\/?u\//i,'')+')'})
          result.noted=!!saved.id
        } catch { /* Report separately. Never retry an unban to save a note. */ }
      }
      try {live=(await read()).conversation} catch {return result}
      if (!live || live.id!==id || live.participant?.name!==sender || !allowed(live,sub) ||
          live.lastUpdated!==t.lastUpdated || live.numMessages!==all.length ||
          live.lastUserUpdate!==t.lastUserUpdate || !live.isRepliable) return result
    }
    if (typeof a.body==='string') {
      const sent=await api.reply({conversationId:id,body:a.body.trim(),isAuthorHidden:true,isInternal:false})
        .catch(err=>{if (lift) return undefined; throw err})
      if (lift && sent?.conversation?.id!==id) return result
      if (sent?.conversation?.id!==id) throw new Error('Unconfirmed reply')
      result.sent=true
      try {live=(await read()).conversation} catch {return result}
      if (!live || live.id!==id || !allowed(live,sub) || live.lastUserUpdate!==t.lastUserUpdate ||
          live.numMessages!==all.length+1) return result
      const tail=Object.values(live.messages??{}).sort((a,b)=>(a.date??'').localeCompare(b.date??'')).at(-1)
      if (!tail?.author?.isMod || tail.isInternal || (tail.bodyMarkdown||tail.body||'').trim()!==a.body.trim()) return result
      if (threadNote) {
        // A reply that reached the member must never be retried to recover a private note.
        const before=new Set(Object.values(live.messages).map(m=>m.id))
        try {
          await api.reply({conversationId:id,body:threadNote.trim(),isAuthorHidden:false,isInternal:true})
          const after=(await read()).conversation as Thread|undefined
          if (!after || after.id!==id || !allowed(after,sub,true)) return result
          const added=Object.values(after.messages).filter(m=>m.id && !before.has(m.id))
          if (!added.some(m=>m.isInternal && (m.bodyMarkdown||m.body||'').trim()===threadNote.trim())) return result
          result.noted=true
          if (after.lastUserUpdate!==t.lastUserUpdate || after.numMessages!==all.length+2 ||
              after.state==='Archived' || added.length!==1) return result
        } catch {return result}
      }
    }
    try {
      const archived=await api.archiveConversation(id)
      result.closed=archived.conversation?.id===id && archived.conversation.state==='Archived'
    } catch { /* Keep the confirmed send separate from an unconfirmed archive. */ }
    return result
  }
  const followup=op==='mailFollowup' && canArchive && !initialUser?.muteStatus?.isMuted &&
    t.isRepliable===true && last?.id===a.event && a.post===undefined && a.note===undefined &&
    a.close===undefined && a.banKey===undefined
  if (!(followup || (op==='mailReply' && canReply)) || !claim || current !== a.revision ||
      typeof a.body !== 'string' || !a.body.trim() || a.body.length > 1800) throw new MailError()
  // Two moderators may submit against the same last message. Keep the claim on timeout.
  if (!await claim('mail-reply:'+turn)) throw new MailError()
  if (followup) {
    const before=await api.getConversation({conversationId:id,markRead:false})
    const check=before.conversation as Thread|undefined
    if (!check || !allowed(check,sub) || check.id!==id || !check.isRepliable ||
        before.user?.muteStatus?.isMuted || check.lastUpdated!==t.lastUpdated ||
        check.lastUserUpdate!==t.lastUserUpdate || check.numMessages!==all.length ||
        check.participant?.name!==sender) throw new MailError()
  }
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
