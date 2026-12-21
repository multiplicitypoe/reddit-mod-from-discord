import {test} from 'node:test'
import assert from 'node:assert/strict'
import {contributions,example,formAnswers,isApplication} from './application.ts'
import {mailAction} from './mail.ts'
import type {RedditLike,CommentLike} from './rpc.ts'

const form=[1,2,3,4,5].map(i=>'**'+i+'. Question?**\n\nAnswer').join('\n\n')
const comment={id:'t1_a',subredditName:'Example',authorName:'example_guest',body:'Reply',createdAt:new Date(),
  parentId:'t1_b',postId:'t3_c'} as CommentLike
function source(rows:CommentLike[]) {
  return {
    getCommentsByUser:()=>({get:async()=>rows}),getPostsByUser:()=>({get:async()=>[]}),
    getCommentById:async(id:string)=>id===comment.id ? comment : {...comment,id,body:'Earlier'},
    getPostById:async()=>({id:comment.postId,subredditName:'Example',title:'Post'}),
  } as unknown as RedditLike
}
test('application sample excludes unrelated content, counts distinct items and retains context',async()=>{
  const reddit=source([comment,comment,{...comment,id:'t1_d',subredditName:'Other',body:'Other content'}])
  const args=[reddit,comment.authorName,['example','second']] as const
  const result=await contributions(...args)
  const deep=Array.from({length:150},(_,i)=>({...comment,id:'t1_'+i}))
  const expanded=await contributions(source(deep),comment.authorName,['example'])
  assert.equal(expanded.sample.length,150)
  assert.equal(expanded.limited,false)
  assert.equal(result.sample.length,1)
  assert.equal(result.activity[0]!.comments,1)
  assert.equal(result.days,1)
  assert.equal(result.limited,false)
  assert.equal(JSON.stringify(result).includes('Other content'),false)
  assert.equal((await example(...args,comment.id))?.parent,'Earlier')
  assert.equal(await example(reddit,'different',['example'],comment.id),undefined)
  assert.equal(await example(reddit,comment.authorName,['other'],comment.id),undefined)
  assert.equal((await contributions(source([]),'example_guest',['example'])).limited,true)
  assert.equal((await contributions(source(Array(1000).fill(comment)),comment.authorName,['example'])).limited,true)
})
test('exact application form only',()=>{
  assert.ok(isApplication('[Apply] Mod Application'))
  assert.ok(!isApplication('[Apply] Mod Application help'))
  assert.ok(formAnswers(form))
  assert.ok(!formAnswers(form.replace('4.', '3.')))
  assert.ok(!formAnswers(form.slice(0,-6)))
})
test('automatic application notes require unchanged initial turn, are internal only and cannot close',async()=>{
  // Use the configured community pair without putting live identifiers into test fixtures.
  const {appealCommunities}=await import('./mail.ts')
  const sub=appealCommunities[0]!
  const member={name:'example_guest'}
  const date=new Date().toISOString()
  const first={id:'one',author:member,bodyMarkdown:form,date}
  const thread={id:'abc',conversationType:'sr_user',participant:member,owner:{displayName:sub},state:'New',
    lastUpdated:date,lastUserUpdate:date,isRepliable:true,numMessages:1,subject:'[apply] mod application',messages:{one:first}}
  const calls:unknown[]=[]
  const api={getConversation:async()=>({conversation:thread}),reply:async(a:{body:string})=>{
    calls.push(a)
    Object.assign(thread.messages,{two:{id:'two',isInternal:true,bodyMarkdown:a.body,date}})
    // The first private note returns the application to its own inbox.
    Reflect.deleteProperty(thread,'state')
    thread.numMessages++
    return {conversation:thread}
  }}
  const note='🟡 Application · Short sample'
  const run=(changes={},op='mailNote')=>mailAction(api as never,op,
    {id:'abc',application:true,revision:date+'/1/one',event:'one',note,close:false,...changes},
    sub,async()=>{throw Error()},async()=>true,undefined,source([]))
  for (const bad of [{close:true},{body:'reply'},{revision:'old'},{event:'old'},{note:'other'}])
    await assert.rejects(run(bad))
  await assert.rejects(run({},'mailReply'))
  first.date=new Date(Date.now()-7200000).toISOString()
  await assert.rejects(run())
  first.date=date
  assert.deepEqual(await run(),{noted:true,closed:false})
  const {allowed}=await import('./mail.ts')
  assert.ok(allowed(thread as never,sub))
  for(const fields of [{subject:'Other'},{state:'Filtered'},{state:'Archived'},{isRepliable:false},{messages:{}},
      {participant:{name:'different'}},{messages:{one:{...first,bodyMarkdown:'No form'}}}])
    assert.ok(!allowed({...thread,...fields} as never,sub))
  await assert.rejects(run({revision:date+'/2/one/note:two'}))
  assert.deepEqual(calls,[{conversationId:'abc',isAuthorHidden:false,isInternal:true,body:note}])
})
