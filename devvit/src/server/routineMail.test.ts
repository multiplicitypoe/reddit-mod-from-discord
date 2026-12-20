import {test} from 'node:test'
import assert from 'node:assert/strict'
import {intent,routineMail,threadLink} from './routineMail.ts'

function fixture(){
  const now=new Date().toISOString()
  const author={name:'Example',isMod:false}
  const message={id:'msg',bodyMarkdown:'Where is the daily questions thread?',author,date:now,isInternal:false}
  const pin={id:'t3_first',title:'Questions Thread - October 4, 2026',createdAt:new Date(),
    authorName:'AutoModerator',subredditName:'ExampleSub',stickied:true,archived:false,locked:false,removed:false,spam:false}
  const t={owner:{displayName:'ExampleSub'},conversationType:'sr_user',participant:author,id:'mail',
    state:'New',isRepliable:true,subject:'Help',lastUserUpdate:now,lastUpdated:now,numMessages:1,messages:{msg:message}}
  const user={name:author.name,banStatus:{isBanned:false},muteStatus:{isMuted:false}}
  const sent:unknown[]=[]
  const claims=new Set<string>()
  let live=false,allowed=true
  const deps={
    api:{
      getConversation:async(q:unknown)=>{assert.deepEqual(q,{conversationId:'mail',markRead:false});return {conversation:t,user}},
      reply:async(q:unknown)=>{sent.push(q);return {conversation:t}},
    },
    pins:async()=>[pin],live:async()=>live,withinLimit:async()=>allowed,
    claim:async(key:string)=>{assert.equal(key,'mail-reply:mail:msg');if(claims.has(key))return false;claims.add(key);return true},
  }
  return {t,message,user,sent,deps,pin,enable:()=>{live=true},limit:()=>{allowed=false},
    run:()=>routineMail('examplesub','mail','msg',deps as never)}
}

test('observe first, then send once with a local verified pin',async()=>{
  const f=fixture()
  assert.equal(await f.run(),'preview-thread')
  assert.deepEqual(f.sent,[])
  f.enable()
  assert.equal(await f.run(),'sent')
  assert.equal(await f.run(),'claimed')
  assert.deepEqual(f.sent,[{conversationId:'mail',isAuthorHidden:true,isInternal:false,
    body:"Hey, here's today's [Questions Thread](https://www.reddit.com/comments/first/). You can ask there as a comment."}])
})
test('exact missing link request, never an appeal or an inferred decision',async()=>{
  const f=fixture()
  f.message.bodyMarkdown='Why was my post removed?'
  assert.equal(await f.run(),'preview-link')
  f.enable()
  Object.assign(f.user,{recentPosts:{one:{}}})
  assert.equal(await f.run(),'skip')
  assert.equal(intent('Help','Why was my post removed? I am appealing'),undefined)
  assert.equal(intent('Ban','Where is the questions thread?'),undefined)
  assert.equal(intent('Help','Where is the questions thread? https://example.org'),undefined)
  assert.equal(intent('Help','Why was my post removed? https://example.org'),undefined)
  assert.deepEqual(f.sent,[])
})
test('never use a stale or ambiguous pin',()=>{
  const {pin}=fixture()
  for(const p of [{subredditName:'other'},{archived:true},{removed:true},{spam:true},{locked:true},{stickied:false},
    {title:'Other thread'},{id:'t3_/malformed'},{authorName:'other'},{createdAt:new Date(0)}])
    assert.equal(threadLink([{...pin,...p}],'examplesub',Date.now()),undefined)
  assert.equal(threadLink([pin,pin],'examplesub',Date.now()),undefined)
})
test('skip blocked, changed, incomplete, old and private conversations',async()=>{
  for(const update of [{state:'Appeals'},{state:'Archived'},{numMessages:2},{lastUpdated:'yesterday'},
      {isAuto:true},{isInternal:true},{owner:{displayName:'other'}},{isRepliable:false},{id:'other'}]){
    const f=fixture();f.enable();Object.assign(f.t,update);assert.equal(await f.run(),'skip')
  }
  for(const update of [{banStatus:{}},{banStatus:{isBanned:true}},{muteStatus:{isMuted:true}},{name:'another'}]){
    const f=fixture();f.enable();Object.assign(f.user,update);assert.equal(await f.run(),'skip')
  }
  for(const update of [{author:{isMod:true,name:'Example'}},{date:'old'},{id:'old'},{isInternal:true}]){
    const f=fixture();f.enable();Object.assign(f.message,update);assert.equal(await f.run(),'skip')
  }
  const f=fixture();f.enable()
  f.deps.pins=async()=>{f.t.numMessages++;return [f.pin]}
  assert.equal(await f.run(),'changed')
  assert.deepEqual(f.sent,[])
})
test('limit and ambiguous timeout never cause an automatic resend',async()=>{
  const f=fixture();f.enable();f.limit()
  assert.equal(await f.run(),'limit')
  const g=fixture();g.enable()
  g.deps.api.reply=async()=>{throw new Error('private')}
  assert.equal(await g.run(),'unconfirmed')
  assert.equal(await g.run(),'claimed')
})
