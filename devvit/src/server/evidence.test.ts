import assert from 'node:assert/strict'
import {test} from 'node:test'
import {discussionEvidence} from './evidence.ts'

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
  for(const flag of [{numberOfReports:0},{nsfw:true},{removed:true},{approved:true}]){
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
