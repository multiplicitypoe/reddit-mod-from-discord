import assert from 'node:assert/strict'
import {test} from 'node:test'
import {topicCheck} from './topics.ts'

const posts = Array.from({length:6},(_,i)=>({subredditName:'examplesub',id:'t3_abc'+i,authorId:'t2_'+i,title:'Server latency spikes every evening'}))
function api(rows:object[], model?:object) {
  return {
    getTopPosts:(opts:{limit:number})=>({get:async(n:number)=>{assert.equal(opts.limit,50);assert.equal(n,50);return rows}}),
    getWikiPage:async()=>{if(!model) throw new Error('no page');return {content:JSON.stringify(model)}}
  } as never
}
test('a missing private page cannot prevent a direct suggestion',async()=>{
 const data=await topicCheck('examplesub',api([...posts,{...posts[0],id:'t3_new'}]))
 assert.equal(data.ids?.length,6)
 assert.deepEqual(Object.keys(data).sort(),['at','ids','topic'])
})
test('independent authors, specific complaint and current public posts required', async()=>{
 for(const change of [{authorId:'t2_1'},{removed:true},{subredditName:'elsewhere'},{locked:true},{title:'Server update'},{title:'How to fix server latency spikes'}]){
   const rows=[...posts.slice(1,5),{...posts[0],...change}]
   assert.equal((await topicCheck('examplesub',api(rows))).ids,undefined)
 }
})
test('accept current model themes and discard stale or removed links',async()=>{
 const model={at:Math.floor(Date.now()/1000),topic:'Other issue',ids:posts.map(p=>p.id)}
 const rows=posts.map(p=>({...p,title:'A different subject'}))
 assert.equal((await topicCheck('examplesub',api(rows,model))).topic,model.topic)
 assert.equal((await topicCheck('examplesub',api(rows,{...model,at:0}))).topic,undefined)
 assert.equal((await topicCheck('examplesub',api(rows.slice(0,4),model))).topic,undefined)
})
