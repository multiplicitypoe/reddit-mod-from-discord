import {appealCommunities,mailSignals} from './mail.ts'
import {test} from 'node:test'
import assert from 'node:assert/strict'
import {handleRpc, type RedditLike} from './rpc.ts'

function harness() {
  const sent: unknown[] = []
  let perms = ['mail']
  const member = {name:'Guest_Example'}
  const owner = {displayName:'ExampleSub'}
  const thread = {owner, conversationType:'sr_user', participant:member, id:'abc', state:'New', isRepliable:true, subject:'Question',
    lastUserUpdate:'today', lastUpdated:'today', numMessages:2,
    messages:{one:{id:'one',date:'1',isInternal:true,body:'private note'},
      two:{id:'two',date:'2',bodyMarkdown:'Hello',author:member}}}
  const claims = new Set<string>()
  const other = {...thread,owner:{displayName:'another'},id:'def'}
  const api = {
    getModerators: () => ({get:async () => [{username:'Mod_Example',moderatorInfo:{modPermissions:perms}}]}),
    modMail:{
      getConversations: async () => ({conversations:{abc:thread,def:other}}),
      getConversation: async ({conversationId,markRead}:{conversationId:string,markRead:boolean}) => {
        assert.equal(markRead,false)
        return {participantSubreddit:{},conversation:conversationId==='abc' ? thread : other}
      },
      reply: async (args:unknown) => {sent.push(args);return {conversation:thread}},
    },
  }
  const run = (op:string, args={}) => handleRpc({op,args:{actingMod:'Mod_Example',id:'abc',
    subreddit:'examplesub',body:'Thanks',revision:'today/2/two',...args}}, api as unknown as RedditLike, 'examplesub',
    undefined, async key => {if(claims.has(key)) return false;claims.add(key);return true})
  return {run,sent,thread,api,users:()=>{perms=['mail','access']},both:()=>{perms=["mail","posts"]},revoke:()=>{perms=['posts']}}
}

test('list and thread are scoped and leave private notes out',async()=>{
  const {run}=harness()
  assert.deepEqual(await run('mailList'), {items:[{id:'abc',subject:'Question',updated:'today'}]})
  assert.deepEqual(await run('mailOpen'), {id:'abc',subject:'Question',member:'Guest_Example',revision:'today/2/two',
    canReply:true,single:false,lastMemberId:'two',archived:false,context:[],messages:[{mod:false,date:'2',text:'Hello'}]})
  for (const op of ['mailOpen','mailReply']) await assert.rejects(run(op,{id:'def'}))
})
test('permission is checked again after opening',async()=>{
  const {run,revoke,sent}=harness()
  await run('mailOpen')
  for(const op of ['mailList','mailOpen','mailReply']){
    await assert.rejects(run(op,{actingMod:'SomeoneElse'}))
    await assert.rejects(run(op,{subreddit:'another'}))
  }
  revoke()
  for(const op of ['mailList','mailOpen','mailReply']) await assert.rejects(run(op))
  assert.equal(sent.length,0)
})
test('refuse stale, archived, internal, automation, missing owner and closed conversations',async()=>{
  for(const change of [{lastUpdated:'later'},{state:'Archived'},{isInternal:true},{isAuto:true},
    {owner:null},{conversationType:'internal'},{conversationType:'sr_sr'},{conversationType:undefined},{isRepliable:false},{numMessages:3},{participant:{name:'another'}}]){
    const {run,thread,sent}=harness()
    Object.assign(thread,change)
    await assert.rejects(run('mailReply'))
    assert.equal(sent.length,0)
  }
})
test('one reply per last message even with simultaneous clicks',async()=>{
  const {run,sent}=harness()
  const outcomes=await Promise.allSettled([run('mailReply'),run('mailReply')])
  assert.equal(outcomes.filter(x=>x.status==='fulfilled').length,1)
  assert.deepEqual(sent,[{conversationId:'abc',body:'Thanks',isAuthorHidden:true,isInternal:false}])
})
test('an uncertain write consumes the claim and the SDK error stays private',async()=>{
  const {run,api}=harness()
  api.modMail.reply=async()=>{throw Error('private example body')}
  await assert.rejects(run('mailReply'),/^Error: mail request unconfirmed$/)
  await assert.rejects(run('mailReply'),/reopen this thread/)
})

test('rechecks linked content on submit',async()=>{
  const {thread,api,run,sent}=harness()
  thread.subject='My post was removed'
  thread.messages.two.bodyMarkdown='https://redd.it/abc'
  let approved=true
  Object.assign(api,{getPostById:async()=>({id:'t3_abc',subredditName:'examplesub',
    authorName:'Guest_Example',title:'Sample',approved})})
  const opened=await run('mailOpen') as {revision:string}
  assert.ok(opened.revision.startsWith('today/2/two/t3_abc:approved:'))
  approved=false
  await assert.rejects(run('mailReply',{revision:opened.revision}))
  assert.equal(sent.length,0)
})

test('mail reconciliation only returns recent local event IDs and excludes notes',async()=>{
  const {api,thread}=harness()
  const now = Date.now()
  thread.lastUpdated = thread.lastUserUpdate = thread.messages.two.date = new Date(now-300000).toISOString()
  thread.messages.one.date = new Date(now-200000).toISOString()
  const check = (at=now)=>mailSignals(api.modMail as never,'examplesub',at)
  assert.deepEqual(await check(),{items:[{cid:'abc',event:'two',at:now-300000,answered:false}]})
  assert.deepEqual(await check(now+3600000),{items:[]})
  thread.lastUpdated = thread.messages.one.date
  assert.deepEqual(await check(),{items:[]})
  Object.assign(thread.messages.one,{isInternal:false,author:{isMod:true}})
  assert.equal((await check()).items[0]?.answered,true)
})

test('older inbox pages omit internal notes and preserve long messages', async () => {
  const {run, thread} = harness()
  for (let n=3;n<=9;n++) Object.assign(thread.messages, {[n]:{id:String(n),date:String(n),body:'x'.repeat(4100)}})
  const last=await run('mailOpen') as {before:number;messages:unknown[]}
  assert.equal(last.before,2)
  assert.equal(last.messages.length,6)
  const first=await run('mailOpen',{before:last.before}) as {before?:number;messages:{text:string}[]}
  assert.equal(first.before,undefined)
  assert.deepEqual(first.messages.map(m=>m.text.length),[5,4100])
  await assert.rejects(run('mailOpen',{before:-1}))
})

test('archive without sending checks the live conversation and only runs once',async()=>{
  const {api,run,sent}=harness()
  Object.assign(api.modMail,{archiveConversation:async(id:string)=>({conversation:{id,state:'Archived'}})})
  const close=()=>run('mailResolve',{close:true,body:undefined})
  await assert.rejects(run('mailResolve',{close:true,revision:'stale'}))
  assert.deepEqual(await close(),{approved:false,sent:false,closed:true})
  await assert.rejects(close())
  assert.equal(sent.length,0)
})
test('a reply without a confirmed matching last message leaves the case open',async()=>{
  const {run,sent}=harness()
  assert.deepEqual(await run('mailResolve',{close:true}),{approved:false,sent:true,closed:false})
  assert.equal(sent.length,1)
  await assert.rejects(run('mailReply'))
})
test('approval requires both permissions, a stable post and no repost',async()=>{
  const {api,thread,run,both}=harness()
  thread.subject='Post removed https://redd.it/xyz'
  const post={id:'t3_xyz',subredditName:'ExampleSub',authorName:thread.participant.name,
    removedByCategory:'moderator',title:'Example tip',body:'An example',createdAt:new Date(),
    numberOfReports:0,userReportReasons:[],modReports:[],approved:false,approve:async()=>{post.approved=true}}
  let copy={...post,id:'t3_duplicate',removedByCategory:'',body:'A revised example'}
  let recent:unknown[]=[copy]
  Object.assign(api,{getPostById:async(id:string)=>id===post.id?post:copy,getPostsByUser:()=>({get:async()=>recent})})
  const open=async()=>await run('mailOpen') as {revision:string;context:{restoreBlock?:string;replacement?:string;restorable?:boolean}[]}
  const original=await open()
  assert.equal(original.context[0]!.restoreBlock,'duplicate')
  assert.equal(original.context[0]!.replacement,copy.id)
  assert.ok(!original.context[0]!.restorable)
  copy={...copy,removedByCategory:'moderator'}
  assert.ok(!(await open()).context[0]!.replacement)
  let revision=original.revision
  const go=()=>run('mailResolve',{revision,post:post.id,close:false,body:undefined})
  await assert.rejects(go())
  both()
  await assert.rejects(go())
  recent=[]
  await assert.rejects(go())
  revision=(await open()).revision
  assert.notEqual(revision,original.revision)
  recent=[copy]
  await assert.rejects(go())
  recent=[]
  post.numberOfReports=1
  await assert.rejects(go(), /approval preflight conflict/)
  assert.equal(post.approved,false)
  post.numberOfReports=0
  assert.deepEqual(await go(),{approved:true,sent:false,closed:false})
})

test('closed cases keep their visible exchange but cannot be acted on again',async()=>{
  const {thread,run,sent}=harness()
  thread.state='Archived'
  Object.assign(thread.messages,{three:{id:'three',author:{isMod:true},date:'3',body:'Answered'}})
  thread.numMessages=3
  const page=await run('mailOpen') as {messages:{text:string}[],canReply:boolean,archived:boolean,lastMemberId:string}
  assert.deepEqual(page.messages.map(m=>m.text),['Hello','Answered'])
  assert.equal(page.archived,true)
  assert.equal(page.canReply,false)
  assert.equal(page.lastMemberId,'two')
  assert.deepEqual(await run('mailList'),{items:[]})
  await assert.rejects(run('mailReply',{revision:'today/3/three'}))
  await assert.rejects(run('mailResolve',{revision:'today/3/three',close:true}))
  assert.equal(sent.length,0)
  await assert.rejects(run('mailOpen',{actingMod:'OtherMod'}))
  thread.owner.displayName='AnotherSub'
  await assert.rejects(run('mailOpen'))
})

test('appeal context uses only the participant and local ban and unban events',async()=>{
  const {api,thread,run}=harness()
  thread.state='Appeals'
  Object.assign(api.modMail,{getConversation:async()=>({conversation:thread,user:{name:thread.participant.name,id:'t2_abc',
    banStatus:{isBanned:true,isPermanent:true,reason:'Rule example'},muteStatus:{isMuted:false}}})})
  Object.assign(api,{getModerationLog:({type}:{type:string})=>({get:async()=>['t2_other','t2_abc'].map(id=>({
    type,createdAt:new Date('2025-02-01'),target:{id},details:'Private note'}))})})
  const response=await run('mailOpen') as {appealInfo:{history:unknown[],banned:boolean}}
  assert.equal(response.appealInfo.history.length,2)
  assert.equal(response.appealInfo.banned,true)
  assert.ok(!JSON.stringify(response).includes('Private note'))
})
test('comment approval requires a member link, both permissions and stable removal with no other decision',async()=>{
  const {api,thread,run,both}=harness()
  const path='/r/examplesub/comments/post/demo/c1/'
  thread.subject='My removed comment https://reddit.com'+path
  const comment={id:'t1_c1',body:'A short reply',permalink:path,subredditName:'ExampleSub',authorName:thread.participant.name,
    createdAt:new Date(),removed:true,approved:false,spam:false,locked:false,edited:false,numReports:0,userReportReasons:[],modReports:[],
    approve:async()=>{comment.approved=true;comment.removed=false}}
  let actor='AnotherMod'
  Object.assign(api,{getCommentById:async()=>comment,getModerationLog:()=>({get:async()=>[
    {type:'removecomment',moderatorName:actor,target:{id:comment.id}}]})})
  const {revision}=await run('mailOpen') as {revision:string}
  const go=()=>run('mailResolve',{revision,post:comment.id,close:false,body:undefined})
  await assert.rejects(go())
  both()
  await assert.rejects(go())
  actor='AutoModerator'
  for(const changes of [{edited:true},{numReports:1},{body:'Changed'},{spam:true},{locked:true},{authorName:'other'}]){
    const before={...comment}
    Object.assign(comment,changes)
    await assert.rejects(go())
    Object.assign(comment,before)
  }
  assert.equal(comment.approved,false)
  assert.deepEqual(await go(),{approved:true,sent:false,closed:false})
})

test('archive after our reply needs the exact latest public turn and cannot send again',async()=>{
  const {thread,run,sent,api}=harness()
  Object.assign(thread.messages,{three:{id:'three',date:'3',author:{isMod:true},body:'Answered'}})
  thread.numMessages=3
  Object.assign(api.modMail,{archiveConversation:async(id:string)=>({conversation:{id,state:'Archived'}})})
  const {revision,canArchive,canReply}=await run('mailOpen') as {revision:string,canArchive:boolean,canReply:boolean}
  assert.ok(canArchive && !canReply)
  const close=()=>run('mailResolve',{revision,body:undefined,close:true})
  await assert.rejects(run('mailResolve',{revision,close:true}))
  await assert.rejects(run('mailResolve',{close:true,body:undefined}))
  thread.numMessages=4
  await assert.rejects(close())
  thread.numMessages=3
  assert.deepEqual(await close(),{approved:false,sent:false,closed:true})
  assert.equal(sent.length,0)
})
test('private account details cannot be sent through either reply route',async()=>{
  for (const op of ['mailReply','mailResolve']) {
    const {run,sent}=harness()
    await assert.rejects(run(op,{close:true,body:'Detected ban evasion'}))
    assert.equal(sent.length,0)
  }
})
test('an edit outside the preview changes the revision',async()=>{
  const {api,thread,run}=harness()
  thread.subject='https://redd.it/abc'
  const post={id:'t3_abc',title:'Example',body:'x'.repeat(1302),edited:true,authorName:thread.participant.name,subredditName:'ExampleSub'}
  Object.assign(api,{getPostById:async()=>post})
  const read=async()=> (await run('mailOpen') as {revision:string}).revision
  const old=await read()
  post.body+='y'
  assert.notEqual(old,await read())
})

test('explanation comes from a verified outgoing notice for this ban only',async()=>{
  const {findBanNotice}=await import('./mail.ts')
  const notice={id:'n1',isAuto:true,conversationType:'sr_user',owner:{displayName:'ExampleSub'},
    participant:{name:'Guest_Example'},messages:{one:{author:{isMod:true},date:'2025-05-05T04:00:00Z',
    bodyMarkdown:'You have been banned from participating in ExampleSub for 3 days.\nNote from the moderators:\n> See the harassment rule.\n> Examples of your posts follow.'}}}
  const data={name:'Guest_Example',banStatus:{isBanned:true,endDate:'2025-05-08T04:00:00Z'},
    recentConvos:{n1:{id:'n1',subject:'Temporarily banned from ExampleSub'}}}
  const thread={participant:notice.participant,lastUserUpdate:'2025-05-05T05:00:00Z'}
  const run=(changes={})=>findBanNotice({getConversation:async({markRead}:{markRead:boolean})=>{
    assert.equal(markRead,false)
    return {conversation:{...notice,...changes}}
  }} as unknown as Parameters<typeof findBanNotice>[0],'examplesub',thread as Parameters<typeof findBanNotice>[2],data as Parameters<typeof findBanNotice>[3])
  assert.deepEqual(await run(),{id:'n1',days:3,conduct:true,examples:true})
  for(const bad of [{isAuto:false},{owner:{displayName:'other'}},{isInternal:true},{participant:{name:'Other'}},
        {messages:{one:{...notice.messages.one,isInternal:true}}},{messages:{one:{...notice.messages.one,author:{isMod:false}}}}])
    assert.equal(await run(bad),undefined)
  data.banStatus.endDate='2025-06-08T04:00:00Z'
  assert.equal(await run(),undefined)
})

test('a member replying to a notice can reach a moderator without exposing internal notes',async()=>{
  const {api,thread,run,sent}=harness()
  const now=Date.now()
  const when=new Date(now-1000).toISOString()
  thread.lastUpdated=thread.lastUserUpdate=thread.messages.two.date=when
  thread.messages.one.date=new Date(now-2000).toISOString()
  Object.assign(thread,{isAuto:true,state:'Appeals',numMessages:3})
  Object.assign(thread.messages,{notice:{id:'notice',date:new Date(now-3000).toISOString(),
    author:{isMod:true},body:'The garden committee has revoked your watering can.'}})
  const signals=()=>mailSignals(api.modMail as never,'examplesub',now)
  assert.deepEqual((await signals()).items,[{cid:'abc',event:'two',at:now-1000,answered:false}])
  const v=await run('mailOpen') as {messages:unknown[],canReply:boolean,revision:string,context:unknown[]}
  assert.equal(v.messages.length,2)
  assert.equal(v.canReply,true)
  assert.deepEqual(v.context,[])
  assert.equal(sent.length,0)
  await run('mailReply',{revision:v.revision})
  assert.equal(sent.length,1)
  thread.state='Archived'
  assert.deepEqual((await signals()).items,[])
  await assert.rejects(run('mailReply',{revision:v.revision}))
})

test('a notice alone, a note or a different sender cannot stand in for the participant',async()=>{
  for (const change of [{isInternal:true},{author:{isMod:true,name:'Guest_Example'}},
    {date:'invalid'},{author:{name:'unrelated'}},{id:''}]) {
    const {thread,run,sent}=harness()
    thread.lastUpdated=thread.lastUserUpdate=thread.messages.two.date=new Date().toISOString()
    Object.assign(thread,{isAuto:true})
    Object.assign(thread.messages.two,change)
    await assert.rejects(run('mailOpen'))
    assert.deepEqual(await run('mailList'),{items:[]})
    assert.equal(sent.length,0)
  }
})

function appealed() {
  const h=harness()
  const {api,thread}=h
  thread.state='Appeals'
  const user={name:thread.participant.name,banStatus:{isBanned:true,isPermanent:true},muteStatus:{isMuted:false}}
  const ban={username:user.name,date:new Date('2025-05-01'),note:'private context'}
  const actions:string[]=[]
  Object.assign(api,{
    getBannedUsers:({subredditName,username}:Record<string,string>)=>({get:async()=>{
      assert.equal(subredditName,'examplesub')
      assert.equal(username,user.name)
      return user.banStatus.isBanned?[ban]:[]
    }}),
    unbanUser:async(name:string,sub:string)=>{
      assert.deepEqual([name,sub],[user.name,'examplesub'])
      user.banStatus.isBanned=false
      actions.push('unban')
    },
    addModNote:async({note}:Record<string,string>)=>{actions.push(note!);return {id:'note'}}
  })
  Object.assign(api.modMail,{
    getConversation:async()=>({conversation:structuredClone(thread),user}),
    reply:async(a:{body:string;isAuthorHidden:boolean;isInternal:boolean})=>{
      assert.equal(a.isAuthorHidden,true)
      assert.equal(a.isInternal,false)
      actions.push(a.body)
      thread.numMessages++
      Object.assign(thread.messages,{three:{id:'three',date:'3',body:a.body,author:{isMod:true}}})
      return {conversation:thread}
    },
    archiveConversation:async()=>{actions.push('archive');thread.state='Archived';return {conversation:thread}}
  })
  const open=async()=> (await h.run('mailOpen') as {banKey:string}).banKey
  return {...h,ban,user,actions,open}
}

test('an appeal needs mail and user permissions, an unchanged ban and a separate explicit operation',async()=>{
  const {run,open,actions,users,ban}=appealed()
  const args={close:true,banKey:await open(),note:'private'}
  assert.match(args.banKey,/^[a-f0-9]{24}$/)
  await assert.rejects(run('mailUnban',args))
  users()
  await assert.rejects(run('mailResolve',args))
  for(const extra of [{post:'t3_x'},{note:'a'.repeat(221)},{close:false},{body:''},{revision:'old'}])
    await assert.rejects(run('mailUnban',{...args,...extra}))
  ban.date=new Date('2025-05-02')
  await assert.rejects(run('mailUnban',args))
  assert.deepEqual(actions,[])
  const fresh={...args,banKey:await open()}
  const results=await Promise.allSettled([run('mailUnban',fresh),run('mailUnban',fresh)])
  assert.equal(results.filter(r=>r.status==='fulfilled').length,1)
  assert.deepEqual(actions,['unban','private (u/Mod_Example)','Thanks','archive'])
})

test('do not promise an unban on an unconfirmed write, keep a failed note separate',async()=>{
  for (const scenario of ['unchanged','failedNote','noNote','newMail','failedSend']) {
    const {users,run,open,api,thread,actions}=appealed()
    users()
    const banKey=await open()
    if (scenario==='unchanged') Object.assign(api,{unbanUser:async()=>{}})
    if (scenario==='failedNote') Object.assign(api,{addModNote:async()=>{throw Error()}})
    if (scenario==='newMail') Object.assign(api,{addModNote:async()=>{thread.lastUpdated='later';return {id:'note'}}})
    if (scenario==='failedSend') Object.assign(api.modMail,{reply:async()=>{throw Error()}})
    const outcome=await run('mailUnban',{close:true,banKey,note:scenario==='noNote'?undefined:'private'}) as Record<string,boolean>
    assert.equal(outcome.unbanned,scenario!=='unchanged')
    assert.equal(outcome.sent,['failedNote','noNote'].includes(scenario))
    assert.equal(outcome.closed,outcome.sent)
    assert.equal(outcome.noted,['newMail','failedSend'].includes(scenario))
    if(!outcome.sent) assert.ok(!actions.includes('Thanks'))
  }
})

test('a private note never enters a public reply, archive only after a confirmed note and no new mail',async()=>{
  for (const scenario of ['open','close','changed','unconfirmed','revoked','stale']) {
    const {api,thread,run,sent,revoke}=harness()
    let archives=0
    Object.assign(api.modMail,{
      reply:async(args:{body:string,isInternal:boolean})=>{
        sent.push(args)
        Object.assign(thread.messages,{three:{id:'three',date:'3',author:{isMod:true},bodyMarkdown:args.body,isInternal:scenario!=='unconfirmed'}})
        thread.numMessages=3
        thread.lastUpdated='later'
        if (scenario==='changed') thread.lastUserUpdate='new'
        return {conversation:thread}
      },
      archiveConversation:async()=>{archives++;return {conversation:{...thread,state:'Archived'}}}
    })
    const args={body:undefined,close:scenario!=='open',note:'Private assessment'}
    await assert.rejects(run('mailNote',{...args,body:'public text'}))
    if(scenario==='revoked') revoke()
    if(scenario==='stale') thread.lastUpdated='later'
    if(['stale','revoked','unconfirmed'].includes(scenario)) await assert.rejects(run('mailNote',args))
    else {
      assert.deepEqual(await run('mailNote',args),{noted:true,closed:scenario==='close'})
      const next=await run('mailOpen') as {revision:string,privateUpdate:boolean,canReply:boolean}
      assert.equal(next.privateUpdate,true)
      assert.equal(next.canReply,true)
      assert.equal(next.revision,'later/3/two/note:three')
      assert.ok(!JSON.stringify(next).includes('Private assessment'))
      await assert.rejects(run('mailNote',args))
    }
    assert.equal(archives,scenario==='close'?1:0)
    assert.deepEqual(sent,['revoked','stale'].includes(scenario)?[]:[{conversationId:'abc',body:'Private assessment',isAuthorHidden:false,isInternal:true}])
  }
})

test('moderator discussion stays internal after a reply and keeps close available',async()=>{
  const {run,thread,api,sent}=harness()
  Object.assign(thread.messages,{three:{id:'three',date:'3',author:{isMod:true},body:'Done'}})
  thread.numMessages++
  api.modMail.reply=async(input:unknown)=>{
    sent.push(input)
    Object.assign(thread.messages,{four:{id:'four',date:'4',author:{isMod:true},body:'Discuss',isInternal:true}})
    thread.numMessages++
    return {conversation:thread}
  }
  const args={body:undefined,note:'Discuss',revision:'today/3/three',close:false}
  await assert.rejects(run('mailNote',{...args,close:true}))
  assert.deepEqual(await run('mailNote',args),{noted:true,closed:false})
  const latest=await run('mailOpen') as {revision:string,canReply:boolean,canArchive:boolean}
  assert.equal(latest.canReply,false)
  assert.equal(latest.canArchive,true)
  assert.ok(!JSON.stringify(latest).includes('Discuss'))
  await assert.rejects(run('mailReply',{revision:latest.revision}))
  thread.state='Archived'
  await assert.rejects(run('mailNote',{...args,revision:latest.revision}))
  assert.deepEqual(sent,[{conversationId:'abc',body:'Discuss',isAuthorHidden:false,isInternal:true}])
})

test('prior evidence belongs to the participant, never a private decision or a member claim',async()=>{
  const {priorNotices,citedComments}=await import('./appealHistory.ts')
  const participant={name:'Guest_Example'}
  const thread={participant,id:'xyz',lastUserUpdate:'2026-02-02'}
  const path='https://www.reddit.com/r/ExampleSub/comments/abc/topic/def/'
  const data={...participant,banStatus:{isBanned:true},recentConvos:{a:{id:'a',subject:'Temporarily banned from ExampleSub'}},
    recentComments:{t1_def:{permalink:path,comment:'Those garden gloves are a bit too small.'}}}
  const first={author:{isMod:true},date:'2025-01-01',body:'You have been banned from participating in ExampleSub for 3 days because [your comment]('+path+')'}
  const end={author:{isMod:true},date:'2025-01-02',body:'You don’t deserve a ban. We’ve unbanned you!'}
  const run=(change={},over={})=>priorNotices({getConversation:async({markRead}:{markRead:boolean})=>{
    assert.equal(markRead,false)
    return {conversation:{id:'a',participant,isAuto:true,owner:{displayName:'ExampleSub'},conversationType:'sr_user',
      messages:{first,end:{...end,...change}},...over}}
  }} as unknown as Parameters<typeof priorNotices>[0],'ExampleSub',thread as Parameters<typeof priorNotices>[2],
    data as unknown as Parameters<typeof priorNotices>[3])
  assert.deepEqual(await run(),[{id:'a',duration:'3d',date:'2025-01-01',target:'t1_def',unban:true,reversed:true}])
  for (const ch of [{isInternal:true},{author:{isMod:false}},{body:'> We have unbanned you.'},{body:'We have not unbanned you.'}])
    assert.equal((await run(ch))[0]?.unban,false)
  for (const ch of [{participant:{name:'other'}},{owner:{displayName:'elsewhere'}},{isAuto:false}])
    assert.deepEqual(await run({},ch),[])
  assert.deepEqual(citedComments(data as unknown as Parameters<typeof citedComments>[0],'ExampleSub','"Those garden gloves are a bit too small."'),['t1_def'])
})

test('show the actual moderator on public replies within the mod inbox only',async()=>{
  const {run,thread}=harness()
  Object.assign(thread.messages.one,{isInternal:false,author:{isMod:true,name:'Mod_Example'}})
  const result=await run('mailOpen') as {messages:{moderator?:string}[]}
  assert.deepEqual(result.messages.map(m=>m.moderator),['Mod_Example',undefined])
})

test('a notice pointer must resolve to an automatic notice for that member, including when archived',async()=>{
  const {thread,run}=harness()
  Object.assign(thread,{isAuto:true,state:'Archived',messages:{one:{date:'2020-01-01',author:{isMod:true},body:'You have been banned from participating in ExampleSub for 5 days.\n> These include comments like "Carol cheats at chess", and "nobody gave me a color".\n> Reasoned criticism is "welcome".'}}})
  const result=await run('mailOpen',{noticeFor:'guest_example'}) as {notice:{duration:string;comments:string[]}}
  assert.equal(result.notice.duration,'5d')
  assert.deepEqual(result.notice.comments,['Carol cheats at chess','nobody gave me a color'])
  await assert.rejects(run('mailOpen',{noticeFor:'other'}))
  await assert.rejects(run('mailOpen',{id:'def',noticeFor:'guest_example'}))
  await assert.rejects(run('mailOpen',{noticeFor:'guest_example',actingMod:''}))
})

test('attribute by role when the message was sent, including former moderators',async()=>{
  const {thread,run}=harness()
  Object.assign(thread.messages.one,{isInternal:false,participatingAs:'moderator',author:{name:'FormerMod',isMod:false}})
  const result=await run('mailOpen') as {messages:{mod:boolean;moderator?:string}[]}
  assert.equal(result.messages[0]?.moderator,'FormerMod')
  assert.equal(result.messages[0]?.mod,true)
})

test('reopen alone rotates claims, rejects stale forms and preserves a fresh reply', async()=>{
  const {thread,api,sent,revoke}=harness()
  const used=new Set<string>(['mail-reply:abc:two'])
  let generation=''
  const claim=Object.assign(async (k:string)=>{if(used.has(k)) return false; used.add(k);return true},{
    generation:async()=>generation,rotate:async()=>{generation='second'}
  })
  let opens=0
  Object.assign(api.modMail,{unarchiveConversation:async (id:string)=>{
    assert.equal(id,'abc');opens++;thread.state='InProgress';return {conversation:thread}
  }})
  const run=(op:string,extra={})=>handleRpc({op,args:{id:'abc',actingMod:'Mod_Example',subreddit:'examplesub',
    event:'two',revision:'today/2/two',...extra}},api as unknown as RedditLike,'examplesub',undefined,claim)
  await assert.rejects(run('mailReopen'))
  thread.state='Archived'
  for(const bad of [{body:'hi'},{event:'older'},{revision:'stale'},{id:'def'},{note:'x'},{post:'t3_foo'}])
    await assert.rejects(run('mailReopen',bad))
  assert.equal(opens,0)
  assert.deepEqual(await run('mailReopen'),{reopened:true})
  assert.equal(sent.length,0)
  await assert.rejects(run('mailReopen'))
  await assert.rejects(run('mailReply',{body:'expired'}))
  const fresh=await run('mailOpen') as {revision:string}
  assert.equal(fresh.revision,'today/2/two/session:second')
  assert.deepEqual(await run('mailReply',{revision:fresh.revision,body:'Fresh'}),{sent:true})
  assert.equal(sent.length,1)
  thread.state='Archived'
  revoke()
  await assert.rejects(run('mailReopen',{revision:fresh.revision}))
  assert.equal(opens,1)
})

test('waiting follow-up is explicit, current, repliable, scoped, and sent once',async()=>{
  const {thread,run,sent}=harness()
  await assert.rejects(run('mailFollowup',{event:'two'}))
  Object.assign(thread.messages,{three:{id:'three',date:'3',isInternal:false,author:{isMod:true},body:'Earlier'}})
  thread.numMessages=3
  const args={event:'two',revision:'today/3/three'}
  await assert.rejects(run('mailReply',args))
  for (const extra of [{revision:'stale'},{event:'first'},{post:'t3_foo'},{close:true},{note:'secret'},{body:'shadowban'},{body:''}])
    await assert.rejects(run('mailFollowup',{...args,...extra}))
  thread.isRepliable=false
  await assert.rejects(run('mailFollowup',args))
  thread.isRepliable=true
  const tries=await Promise.allSettled([run('mailFollowup',args),run('mailFollowup',args)])
  assert.equal(tries.filter(x=>x.status==='fulfilled').length,1)
  assert.deepEqual(sent,[{conversationId:'abc',body:'Thanks',isAuthorHidden:true,isInternal:false}])
})

test('conduct review binds comments to the current appeal, same ban and subsequent activity elsewhere',async()=>{
  const {api,thread,run,sent}=harness()
  thread.owner.displayName=appealCommunities[0]!.toUpperCase()
  thread.state='Appeals'
  const sub={subreddit:appealCommunities[0]!}
  const member=thread.participant.name
  const user={name:member,banStatus:{isBanned:true,isPermanent:true},muteStatus:{isMuted:false}}
  Object.assign(api.modMail,{getConversation:async()=>({conversation:thread,user})})
  const ban={username:member,date:new Date('2020-01-01')}
  const comment={id:'t1_a',postId:'t3_z',authorName:member,subredditName:'other',body:'Example reply',createdAt:new Date('2022-01-01')}
  Object.assign(api,{getBannedUsers:()=>({get:async()=>[ban]}),
    getModerationLog:()=>({get:async()=>[]}),getCommentsByUser:()=>({get:async()=>[
      {...comment,id:'t1_b',authorName:'SomeoneElse'}, {...comment,id:'t1_c',subredditName:appealCommunities[1]!.toUpperCase()},
      {...comment,id:'t1_d',removed:true},{...comment,id:'t1_e',createdAt:new Date('2019-01-01')},
      comment,comment]})})
  const read=(args:object)=>handleRpc({op:'mailOpen',args:{actingMod:'Mod_Example',id:'abc',...sub,...args}},
    api as unknown as RedditLike,appealCommunities[0]!)
  const {revision,banKey}=await read({}) as {revision:string;banKey:string}
  const request={revision,banKey,conduct:true}
  const result=await read(request) as {comments:unknown[]}
  assert.deepEqual(result.comments,[{path:'/comments/z/_/a/',date:'2022-01-01',body:'Example reply',cut:false}])
  const parent={...comment,id:'t1_parent',authorName:'Another',body:'I disagree.',parentId:'t3_z'}
  const post={id:'t3_z',subredditName:'other',title:'A discussion',body:'An idea'}
  Object.assign(comment,{parentId:parent.id})
  Object.assign(api,{getCommentById:async()=>parent,getPostById:async()=>post})
  const cite={...request,cite:'/comments/z/_/a/'}
  const context=async()=>(await read(cite) as {context:unknown}).context
  assert.deepEqual(await context(),{title:post.title,text:post.body,parents:[{byMember:false,text:parent.body}]})
  await assert.rejects(read({...cite,cite:'/comments/z/_/b/'}))
  await assert.rejects(read({...cite,revision:'stale'}))
  parent.parentId=parent.id
  assert.equal(await context(),null)
  parent.parentId=post.id
  parent.postId='t3_different'
  assert.equal(await context(),null)
  parent.postId=post.id
  parent.body='[removed]'
  assert.equal(await context(),null)
  Object.assign(comment,{parentId:post.id})
  assert.deepEqual(await context(),{title:post.title,text:post.body,parents:[]})
  Object.assign(post,{nsfw:true})
  assert.equal(await context(),null)
  await assert.rejects(read({...request,revision:'old'}))
  await assert.rejects(read({...request,banKey:'stale'}))
  user.banStatus.isPermanent=false
  await assert.rejects(read(request))
  assert.equal(sent.length,0)
})

test('a late appeal can be reviewed before the anniversary, a fresh ban cannot', async()=>{
  const {ban,api,thread}=appealed()
  const sub={subreddit:appealCommunities[0]!}
  Object.assign(thread,{owner:{displayName:sub.subreddit}})
  Object.assign(api,{getBannedUsers:()=>({get:async()=>[ban]}),getCommentsByUser:()=>({get:async()=>[]})})
  const read=(args:object)=>handleRpc({op:'mailOpen',args:{actingMod:'Mod_Example',id:'abc',...sub,...args}},
    api as unknown as RedditLike,sub.subreddit)
  async function review(days:number) {
    ban.date=new Date(Date.now()-days*86400000)
    const {revision,banKey}=await read({}) as {revision:string;banKey:string}
    return read({revision,banKey,conduct:true})
  }
  await assert.rejects(review(170))
  assert.deepEqual((await review(200) as {comments:unknown[]}).comments,[])
})

test('appeal reply and private conversation note are separate, with no archive on a partial write',async()=>{
  for (const op of ['mailUnban','mailResolve']) for (const fail of [false,true]) {
    const {users,run,open,api,thread,actions}=appealed()
    users()
    const banKey=await open()
    const writes:unknown[]=[]
    Object.assign(api.modMail,{reply:async(a:{body:string;isAuthorHidden:boolean;isInternal:boolean})=>{
      writes.push([a.body,a.isInternal,a.isAuthorHidden])
      if (fail && a.isInternal) throw Error()
      const id=String(++thread.numMessages)
      Object.assign(thread.messages,{[id]:{id,date:id,body:a.body,author:{isMod:true},isInternal:a.isInternal}})
      return {conversation:thread}
    }})
    const args={close:true,banKey,threadNote:'Internal reasoning'}
    await assert.rejects(run(op,{...args,banKey:'stale'}))
    await assert.rejects(run(op,{...args,note:'profile'}))
    const result=await run(op,args) as Record<string,boolean>
    assert.deepEqual(writes,[['Thanks',false,true],['Internal reasoning',true,false]])
    assert.equal(result.sent,true)
    assert.equal(!!result.noted,!fail)
    assert.equal(result.closed,!fail)
    assert.deepEqual(actions,[...(op==='mailUnban'?['unban']:[]),...(fail?[]:['archive'])])
  }
})
