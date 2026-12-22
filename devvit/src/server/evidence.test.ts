import assert from 'node:assert/strict'
import {test} from 'node:test'
import {discussionEvidence,questionCopy} from './evidence.ts'

const post={id:'t3_abc',subredditName:'ExAmPle',authorId:'t2_def',numberOfReports:3,score:501,numberOfComments:100,title:'Example'}
const reply={id:'t1_xyz',authorId:'t2_abc',subredditName:'example',postId:post.id,parentId:post.id,body:'x'.repeat(999)}
function service(p:object,comments:object[]=[]){
  return {getPostById:async()=>p,getComments:()=>({get:async()=>comments})} as never
}
test('limit discussion excerpts to live local reported posts above the cutoff',async()=>{
  for(const change of [{removed:true},{nsfw:true},{removedByCategory:'reddit'}, {spam:true},{authorId:null},
     {numberOfReports:0},{approved:true},{score:500},{subredditName:'somewhereelse'},{ignoringReports:true}]){
    assert.deepEqual(await discussionEvidence('example',post.id,service({...post,...change},[reply])),{replies:[]})
  }
})
test('return only visible top-level replies with no account fields',async()=>{
  const invalid=[{spam:true},{removed:true},{bannedAtUtc:1},{authorId:null},{postId:'t3_else'},
    {parentId:'t1_xyz'},{subredditName:'other'},{numReports:1},{collapsedBecauseCrowdControl:true}]
  for(const p of [post,{...post,score:0,numberOfComments:101}]){
    const r=await discussionEvidence('example',post.id,service(p,[reply,...invalid.map(x=>({...reply,...x}))]))
    assert.deepEqual(r.replies,[{id:'t1_xyz',text:'x'.repeat(650)}])
  }
})

test('short public replies on small active reports are available for card context only',async()=>{
  const small={...post,score:2,numberOfComments:3,numberOfReports:1}
  const c={...reply,body:'This is the other game.'}
  const api=service(small,[c,{...c,removed:true},{...c,numReports:2}])
  assert.deepEqual((await discussionEvidence('example',post.id,api,true)).replies,[{id:c.id,text:c.body}])
  assert.deepEqual((await discussionEvidence('example',post.id,api)).replies,[])
  // Reports that arrive after an approval still need their context.
  assert.equal((await discussionEvidence('example',post.id,service({...small,approved:true},[{...c,body:'ai'}]),true)).replies[0]?.text,'ai')
  for(const flag of [{numberOfReports:0},{nsfw:true},{removed:true},{approved:true,numberOfReports:0}]){
    assert.deepEqual((await discussionEvidence('example',post.id,service({...small,...flag},[c]),true)).replies,[])
  }
})

test('a second look uses new public replies under the same restrictions',async()=>{
  const sorts:string[]=[]
  const api={getPostById:async()=>post,getComments:({sort}:{sort:string})=>{
    sorts.push(sort);return {get:async()=>[reply,{...reply,removed:true}]}
  }} as never
  for(const follow of [false,true]){
    assert.equal((await discussionEvidence('example',post.id,api,true,follow)).replies.length,1)
  }
  assert.deepEqual(sorts,['top','new'])
})

test('only link a unique, visible copy from the local mod team in the pinned thread',async()=>{
  const removed={...post,removedByCategory:'moderator',authorName:'guest',createdAt:new Date(1),
    body:'How do I unlock this extra row?',url:'https://i.redd.it/sample.png'}
  const pin={...post,id:'t3_pin',title:'Questions Thread',stickied:true}
  const copy={...reply,authorName:'helper',parentId:pin.id,postId:pin.id,createdAt:new Date(2),
    body:'u/guest asks:\n\n**Sample**\n\n'+removed.body+'\n\n---\n\nMore'}
  const lookup=(comments:object[],source=removed,mods=['helper'])=>questionCopy('example',post.id,{
    getPostById:async()=>source,getHotPosts:()=>({get:async()=>[pin]}),
    getComments:()=>({get:async()=>comments}),
    getModerators:()=>({get:async()=>mods.map(username=>({username}))})
  } as never)
  const receipt={post:post.id,thread:pin.id,comment:copy.id}
  assert.deepEqual(await lookup([copy]),receipt)
  assert.deepEqual(await lookup([{...copy,body:'u/guest asks:\n\n[Image 1]('+removed.url+')'}]),receipt)
  for (const change of [{removed:true},{parentId:'t1_other'},{subredditName:'other'},
    {body:copy.body.replace('guest','other')},{body:copy.body.replace('extra','last')},{createdAt:new Date(0)}]){
    assert.deepEqual(await lookup([{...copy,...change}]),{})
  }
  assert.deepEqual(await lookup([copy],removed,[]),{})
  assert.deepEqual(await lookup([copy,copy]),{})
  assert.deepEqual(await lookup([copy],{...removed,removedByCategory:'reddit'}),{})
})

test('only returns visible same-post author context when requested',async()=>{
  const own={...reply,id:'t1_own',authorId:post.authorId,parentId:'t1_parent',body:'I created this illustration.'}
  const api={...service({...post,authorName:'example_author'},[reply]) as object,
    getCommentsByUser:()=>({get:async()=>[own,own,...[
      {postId:'t3_other'},{authorId:'t2_other'},{subredditName:'other'},{removed:true},
      {spam:true},{bannedAtUtc:2},{numReports:1},{collapsedBecauseCrowdControl:true}
    ].map((v,i)=>({...own,id:'t1_bad'+i,body:'Out of scope',...v}))]})} as never
  const read=(enabled:boolean)=>discussionEvidence('example',post.id,api,true,false,enabled)
  assert.equal('authorReplies' in await read(false),false)
  const data=await read(true)
  assert.deepEqual('authorReplies' in data && data.authorReplies,[own.body])
  assert.equal(data.replies.length,1)
})

test('an AutoMod hold only permits scoped author context',async()=>{
  const read=(category:string,enabled:boolean)=>discussionEvidence('example',post.id,{
    getPostById:async()=>({...post,removedByCategory:category,removed:true,numberOfReports:0,authorName:'example_author'}),
    getCommentsByUser:()=>({get:async()=>[{...reply,authorId:post.authorId,body:'Here is how I made it.'}]})
  } as never,true,false,enabled)
  assert.deepEqual(await read('moderator',true),{replies:[]})
  assert.deepEqual(await read('automod_filtered',false),{replies:[]})
  const data=await read('automod_filtered',true)
  assert.deepEqual(data.replies,[])
  assert.deepEqual('authorReplies' in data && data.authorReplies,['Here is how I made it.'])
})
