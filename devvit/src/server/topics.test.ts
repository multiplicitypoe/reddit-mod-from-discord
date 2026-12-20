import assert from 'node:assert/strict'
import {test} from 'node:test'
import {topicCheck} from './topics.ts'

const posts = Array.from({length:6},(_,i)=>({subredditName:'examplesub',id:'t3_abc'+i,authorId:'t2_'+i,title:'Server latency spikes every evening'}))
function api(rows:object[]) {
  return {
    getTopPosts:(opts:{limit:number})=>({get:async(n:number)=>{assert.equal(opts.limit,50);assert.equal(n,50);return rows}}),
  } as never
}
test('a direct suggestion needs no model input',async()=>{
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
test('unknown themes only include eligible excerpts and listing-local author numbers',async()=>{
 const rows=posts.map(p=>({...p,authorName:'hidden',title:'A different subject',body:'a'.repeat(500)}))
 const data=await topicCheck('examplesub',api([...rows,{...rows[0],id:'t3_more'},
   {...rows[1],removed:true},{...rows[2],nsfw:true},{...rows[3],locked:true}]))
 assert.ok('candidates' in data && data.candidates)
 assert.equal(data.candidates.length,7)
 assert.equal(data.candidates[0]?.author,data.candidates[6]?.author)
 assert.equal(new Set(data.candidates.map(p=>p.author)).size,6)
 assert.ok(data.candidates.every(p=>p.text.length<=421))
 assert.doesNotMatch(JSON.stringify(data), /hidden|t2_/)
})
