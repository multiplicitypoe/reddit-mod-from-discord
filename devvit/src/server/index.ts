import {discussionEvidence, questionCopy} from './evidence.ts'
import {routineMail} from './routineMail.ts'
import {mailSignals} from './mail.ts'
import {topicCheck} from './topics.ts'
import {recordDiscussion, reviewQueue, type Event} from './discussion.ts'
import type {IncomingMessage, ServerResponse} from 'node:http'
import {context, createServer, getServerPort, reddit, redis, settings} from '@devvit/web/server'
import {onCommentReport, onPostReport, onPostUpdate, onIncomingMail, reasonsKey, postSignals} from './reports.ts'
import {handleRpc, type RedditLike, RpcError} from './rpc.ts'

async function readJson(req: IncomingMessage): Promise<unknown> {
  const chunks: Buffer[] = []
  for await (const chunk of req) chunks.push(chunk as Buffer)
  const text = Buffer.concat(chunks).toString('utf8')
  return text ? JSON.parse(text) : {}
}

function send(res: ServerResponse, status: number, body: unknown): void {
  // The Devvit trigger wrapper rejects responses without a Content-Length.
  const text = JSON.stringify(body)
  res.writeHead(status, {'content-type': 'application/json', 'content-length': Buffer.byteLength(text)})
  res.end(text)
}

async function claimReply(key:string) {
  return Boolean(await redis.set(key, '1', {nx:true, expiration:new Date(Date.now() + 86400000)}))
}

claimReply.generation = async (key:string) => (await redis.get(key)) || ''
claimReply.rotate = async (key:string) => {
  // A form lives five minutes and a claim lasts one day.
  const saved=await redis.set(key,String(Date.now()),{expiration:new Date(Date.now()+30*86400000)})
  if (!saved) throw new Error('Could not create a new mail session')
}

const server = createServer(async (req, res) => {
  try {
    if (req.method !== 'POST') return send(res, 404, {error: 'not found'})
    switch (req.url) {
      case '/internal/triggers/on-mod-action': {
        await recordDiscussion(await readJson(req) as Event)
        return send(res, 200, {status:'success'})
      }
      case '/internal/triggers/on-mod-mail': {
        const event = (await readJson(req)) as Parameters<typeof onIncomingMail>[0]
        const result = await onIncomingMail(event, context.subredditName!)
        console.log('mail event ' + result)
        if (result==='sent' && event.conversationId && event.messageId) {
          const sub=context.subredditName!
          const outcome=await routineMail(sub,event.conversationId,event.messageId,{
            api:reddit.modMail,claim:claimReply,
            pins:()=>reddit.getHotPosts({subredditName:sub,limit:10,pageSize:10}).get(10),
            live:async()=>await settings.get('routineReplies')===true,
            withinLimit:async()=>{
              const key='routine-mail:'+new Date().toISOString().slice(0,10)
              const count=await redis.incrBy(key,1)
              if (count===1) await redis.expire(key,172800)
              return count<=5
            },
          })
          console.log('routine mail '+outcome)
        }
        return send(res, 200, {status:result})
      }
      case '/internal/triggers/on-post-update': {
        const result = await onPostUpdate((await readJson(req)) as Parameters<typeof onPostUpdate>[0], context.subredditName!)
        console.log(`post-update; result=${result}`)
        return send(res, 200, {status: result})
      }
      case '/internal/triggers/on-post-report': {
        const result = await onPostReport((await readJson(req)) as Parameters<typeof onPostReport>[0])
        console.log(`post-report; result=${result}`)
        return send(res, 200, {status: result})
      }
      case '/internal/triggers/on-comment-report': {
        const result = await onCommentReport((await readJson(req)) as Parameters<typeof onCommentReport>[0])
        console.log(`comment-report; result=${result}`)
        return send(res, 200, {status: result})
      }
      case '/external/rpc': {
        const body = await readJson(req)
        const op = (body as {op?: unknown})?.op
        if (op === 'reportSignals') {
          const signals=await redis.zRange(postSignals,0,999,{by:'rank',reverse:true})
          return send(res,200,{signals})
        }
        if (op === 'mailSignals') {
          try {
            return send(res, 200, await mailSignals(reddit.modMail, context.subredditName!))
          } catch {
            return send(res, 503, {error:'mail unavailable'})
          }
        }
        if (op === 'discussionEvidence' || op === 'questionCopy') {
          const args = (body as {args?: {id?: unknown;brief?:boolean;followup?:boolean;authorContext?:boolean}}).args
          try {
            if (op === 'questionCopy') return send(res, 200, await questionCopy(context.subredditName!, args?.id))
            return send(res, 200, await discussionEvidence(context.subredditName!, args?.id, reddit, args?.brief===true, args?.followup===true, args?.authorContext===true))
          } catch {
            return send(res, 503, {error:'discussion unavailable'})
          }
        }
        if (op === 'topicCheck') return send(res, 200, await topicCheck(context.subredditName!))
        if (op === 'reviewQueue') return send(res, 200, await reviewQueue(context.subredditName!))
        try {
          const result = await handleRpc(body, reddit as unknown as RedditLike, context.subredditName!, id => redis.hGetAll(reasonsKey(id)),
            claimReply)
          console.log(`rpc; op=${String(op)} ok`)
          return send(res, 200, result)
        } catch (err) {
          if (err instanceof RpcError) {
            console.log(`rpc; op=${String(op)} status=${err.status} ${err.message}`)
            return send(res, err.status, {error: err.message})
          }
          throw err
        }
      }
      default:
        return send(res, 404, {error: 'not found'})
    }
  } catch (err) {
    console.error(`server error; ${err instanceof Error ? err.stack : err}`)
    send(res, 500, {error: 'internal error'})
  }
})

server.on('error', err => console.error(`server error; ${err.stack}`))
server.listen(getServerPort())
