import assert from 'node:assert/strict'
import {test} from 'node:test'
import {recordDiscussion, reviewQueue} from './discussion.ts'

test('the local queue only returns older holds without user data',async()=>{
 const p={id:'t3_a',createdAt:new Date(Date.now()-1000000),authorName:'example',title:'example',score:0,numberOfComments:50,removedByCategory:'reddit'}
 const api={getModQueue:({subreddit}:{subreddit:string})=>{
   assert.equal(subreddit,'example')
   return {get:async()=>[p,{...p,approved:true},{...p,createdAt:new Date()},{...p,removedByCategory:'moderator'}]}
 }}
 const db={zRemRangeByScore:async()=>0,zRange:async()=>[]}
 const data=await reviewQueue('example',db as never,api as never)
 assert.deepEqual(data,{entries:[],full:false,held:[{id:p.id,created:Math.floor(p.createdAt.getTime()/1000),busy:true}]})
})

test('only flags a busy removal or two verified authors',async()=>{
 const added:string[]=[]
 const db={zAdd:async(_:string,x:{member:string})=>added.push(x.member),expire:async()=>{},zCard:async()=>2,set:async()=>true,
 zRange:async()=>['t1_a','t1_b'].map(member=>({member,score:Date.now()}))}
 let same=true
 const api={getPostById:async()=>({score:200}),getCommentById:async(id:string)=>({postId:'t3_a',removed:true,authorId:same?'x':id})}
 const base={actionedAt:new Date().toISOString(),moderator:{name:'example'}}
 const run=(action:string,numComments:number)=>recordDiscussion({...base,action,targetPost:{id:'a',score:2,numComments},targetComment:{postId:'a',id:'b'}},db as never,api as never)
 await run('removelink',49)
 await run('removelink',50)
 await run('removecomment',0)
 same=false
 await run('removecomment',0)
 assert.deepEqual(added,['removed:t3_a','t1_b','t1_b','replies:t3_a'])
})
