import {test} from 'node:test'
import assert from 'node:assert/strict'
import {mailContext,recentItems,visibilitySample, type Lookup} from './mailContext.ts'
import type {CommentLike, PostLike} from './rpc.ts'

const user = {name:'ExampleGuest',recentConvos:{},recentComments:{},recentPosts:{
  t3_xyz:{permalink:'/r/examplesub/comments/xyz/demo/'}}}
const own:Lookup = async id => ({id,authorName:'exampleguest',subredditName:'ExampleSub',createdAt:new Date(),
  ...id.startsWith('t3_') ? {title:'Sample',approved:true} : {body:'Comment',removed:true}} as PostLike | CommentLike)
const check = (text:string, lookup:Lookup=own) =>
  mailContext(lookup,'examplesub','ExampleGuest','Where is my post?',text,user)
test('distinguishes linked posts and comments from recent possibilities',async()=>{
  assert.deepEqual(await check('Here https://redd.it/abc'),[{id:'t3_abc',label:'Sample',linked:true,status:'approved'}])
  assert.deepEqual(await check('https://old.reddit.com/r/examplesub/comments/abc/post/xyz/?context=3'),
    [{id:'t1_xyz',label:'Comment',linked:true,status:'removed'}])
  assert.deepEqual(await check('Any idea?'),[{id:'t3_xyz',label:'Sample',linked:false,status:'approved'}])
})
test('no link following, other community, private dispute or unreadable item', async()=>{
  for(const msg of ['https://redd.it.evil.invalid/abc', 'https://reddit.com/r/another/comments/xyz/','appeal','threat','report']){
    let reads=0
    assert.deepEqual(await check(msg, async id=>{reads++;return own(id)}),[])
    assert.equal(reads,0)
  }
  for(const changes of [{authorName:'[deleted]'},{subredditName:'another'},{id:'t3_wrong'}]){
    assert.deepEqual(await check('https://redd.it/abc', async id=>({...await own(id),...changes}) as PostLike),[])
  }
  assert.deepEqual(await check('https://redd.it/abc', async()=>{throw Error('missing')}),[])
})
test('a share link or a link to another site still finds their newest post',async()=>{
  for(const text of ['My post was removed https://www.reddit.com/r/ExampleSub/s/AbC123','My tool post was removed: https://example.com/tool',
      'My post was reported and I did nothing wrong'])
    assert.deepEqual((await check(text)).map(x=>[x.id,x.linked]),[['t3_xyz',false]])
  for(const text of ['My post https://www.reddit.com/r/another/s/AbC123','My post https://redd.it.evil.invalid/abc','I reported a post'])
    assert.deepEqual(await check(text),[])
})
test('limit reads and keep multi-link requests ambiguous',async()=>{
  const links='https://redd.it/a https://redd.it/b https://redd.it/c'
  assert.equal((await check(links)).length,2)
})

test('removal appeals and mixed wording keep both kinds of match visible',async()=>{
  const account={...user,recentComments:{t1_abc:{permalink:'/r/examplesub/comments/post/demo/abc/'}}}
  const read=(text:string)=>mailContext(own,'examplesub','ExampleGuest','Help',text,account)
  assert.deepEqual((await read('I appeal my removed post. The bot left a comment.')).map(x=>x.id),['t3_xyz','t1_abc'])
  assert.deepEqual((await read('My post was falsely reported and removed.')).map(x=>x.id),['t3_xyz'])
  assert.deepEqual((await read('My comment was removed')).map(x=>x.id),['t1_abc'])
  assert.deepEqual(await read('Please reconsider the ban on my removed post'),[])
})
test('lock inquiries surface a visible locked post',async()=>{
  const read:Lookup=async id=>({...await own(id),approved:false,locked:true})
  const items=await mailContext(read,'examplesub','ExampleGuest','Why locked?','Hello',user)
  assert.equal(items[0]?.status,'locked')
  assert.ok(!items[0]?.restorable)
})
test('a link to a notice identifies the member comment immediately above it',async()=>{
  const link='https://reddit.com/r/examplesub/comments/abc/comment/reply/?a=b'
  const lookup:Lookup=async id=>({...await own(id),postId:'t3_abc',...(id==='t1_reply'
    ?{authorName:'AutoModerator',parentId:'t1_xyz',removed:false,body:'Notice'}:{})})
  const items=await mailContext(lookup,'examplesub','ExampleGuest','Review','['+link+']('+link+')')
  assert.equal(items[0]?.id,'t1_xyz')
  assert.equal(items[0]?.notice,'Notice')
  assert.deepEqual(await mailContext(lookup,'examplesub','OtherGuest','Review',link),[])
})
test('a removal timestamp matters even if the comment flag is false',async()=>{
  const read=(approved:boolean)=>check('https://reddit.com/r/examplesub/comments/abc/comment/xyz/',
    async id=>({...await own(id),removed:false,bannedAtUtc:123,approved,edited:false,numReports:0,
      userReportReasons:[],modReports:[],permalink:'/r/examplesub/comments/abc/title/xyz/'}))
  assert.equal((await read(false))[0]?.status,'removed')
  assert.equal((await read(false))[0]?.restorable,true)
  assert.equal((await read(true))[0]?.status,'approved')
  assert.ok(!(await read(true))[0]?.restorable)
})

test('another author only supplies context for a directly linked local post', async()=>{
  const other:Lookup=async id=>({...await own(id),authorName:'OtherGuest',approved:false,
    removedByCategory:'automod_filtered',numberOfReports:0,userReportReasons:[],modReports:[],body:'Sample tool'}) as PostLike
  const result=await check('https://www.reddit.com/r/examplesub/comments/abc/example/',other)
  assert.equal(result[0]?.differentAuthor,true)
  assert.equal(result[0]?.excerpt,'Sample tool')
  assert.equal(result[0]?.restorable,undefined)
  assert.deepEqual(await check('I did not include a link',other),[])
  assert.deepEqual(await check('https://www.reddit.com/r/examplesub/comments/abc/example/def/',other),[])
})

test('earlier visibility requests get local activity, separate from approval targets',()=>{
  const sender={...user,recentComments:{
    a:{permalink:'/r/examplesub/comments/abc/demo/aaa/'},
    b:{permalink:'/r/examplesub/comments/abc/demo/aaa/'},
    c:{permalink:'/r/elsewhere/comments/abc/demo/bbb/'}
  }}
  const request="My comments are disappearing.\nI don't get it."
  assert.deepEqual(visibilitySample('examplesub','exampleguest',request,sender).map(x=>x.id),['t1_aaa','t3_xyz'])
  assert.deepEqual(visibilitySample('examplesub','wrong',request,sender),[])
  assert.deepEqual(visibilitySample('examplesub','exampleguest','Help with my settings',sender),[])
  assert.deepEqual(recentItems('examplesub','exampleguest',sender).map(x=>x.id),['t1_aaa','t3_xyz'])
  assert.deepEqual(recentItems('examplesub','wrong',sender),[])
})

test('visibility follow-ups distinguish unconditional account rules without returning names',async()=>{
  const {accountQuestion,accountRules}=await import('./mailContext.ts')
  assert.ok(accountQuestion("Still shadowbanned?"))
  const managed="# AITOMOD-SHADOWBANS: managed\nauthor: ['Example','Someone']\naction: remove"
  const manual="# Shadowbanned users for ban evasion\n    author: ['example']\n    action: remove"
  assert.deepEqual(accountRules(managed,'examPLE'),['conduct'])
  assert.deepEqual(accountRules(manual,'Example'),['evasion'])
  assert.deepEqual(accountRules(managed+'\n---\n'+manual,'Example'),['conduct','evasion'])
  assert.deepEqual(accountRules(managed+'\nbody: foo','Example'),[])
  assert.deepEqual(accountRules(manual,'exam'),[])
})

test('a link to someone else’s reply leads back to the member’s own post',async()=>{
  const link='https://www.reddit.com/r/examplesub/comments/abc/_/reply/'
  const reads=(author:string):Lookup=>async id=>({...await own(id),postId:'t3_abc',
    ...(id==='t1_reply'?{authorName:'heckler',removed:false,body:'Skill issue, said the skeleton'}:{authorName:author,approved:false,removed:true})}) as PostLike
  const items=await mailContext(reads('exampleguest'),'examplesub','ExampleGuest','My feedback got deleted',link,user)
  assert.deepEqual(items.map(x=>[x.id,x.status]),[['t3_abc','removed']])
  assert.ok(!items[0]?.restorable)
  assert.deepEqual(await mailContext(reads('somebody'),'examplesub','ExampleGuest','My feedback got deleted',link,user),[])
})
test('a locked post is found even when the message mentions muted people or threats',async()=>{
  const read:Lookup=async id=>({...await own(id),approved:false,locked:true})
  const ask=(subject:string,text:string)=>mailContext(read,'examplesub','ExampleGuest',subject,text,user)
  assert.equal((await ask('Campaign Post locked','People keep getting muted over what I never saw as threats.'))[0]?.status,'locked')
  assert.deepEqual(await ask('Campaign Post locked','Why was I banned?'),[])
})
