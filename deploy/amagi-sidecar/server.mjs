import { createServer } from 'node:http'
import { pathToFileURL } from 'node:url'
import amagi, { tools } from '@ikenxuan/amagi'

// No login state, outbound proxy, arbitrary URLs, caller headers or SDK error bodies.
const config = { timeout: 4500, maxContentLength: 4 << 20, maxRedirects: 0, proxy: false }
const ids = { douyin: /^\d{10,20}$/, kuaishou: /^[A-Za-z0-9_-]{6,48}$/, xiaohongshu: /^[a-f0-9]{16,32}$/i }
const missing = { status: 'not_found' }
const denied = { status: 'restricted' }
const blocked = r => [401, 403, 429].includes(r?.error?.http?.status) ||
  /CAPTCHA|LOGIN|RESTRICT|RISK|VERIFY|FORBIDDEN/.test(r?.error?.code || '')
const text = (s, n) => typeof s === 'string' ? s.slice(0, n) : ''
const list = xs => Array.isArray(xs) ? xs : []
function urls(values, max = 4) {
  const out = new Set()
  for (const value of list(values)) {
    const url = typeof value === 'string' ? value : value?.url
    if (typeof url === 'string' && url.length <= 2048 && /^https?:\/\/[^\s]+$/i.test(url)) out.add(url)
    if (out.size === max) break
  }
  return [...out]
}

function pack(id, title, body, pictures, videos, ms) {
  return { status: 'ok', id, title: text(title, 160), text: text(body, 8000),
    images: urls(pictures, 12), videos: urls(videos), duration: Number(ms) > 0 ? Number(ms) / 1000 : 0 }
}

async function douyin(client, id, code, request) {
  if (code) {
    const result = await client.douyin.app.shareCarrierParse({ code_info: code }, request)
    if (!result.success) return blocked(result) ? denied : missing
    const schema = result.data?.data?.schema || ''
    id = tools.douyin.extractWorkId(schema) || /\/(?:detail|video)\/(\d{10,20})(?:[/?#]|$)/.exec(schema)?.[1]
  }
  if (!ids.douyin.test(id)) return missing
  const work = await client.douyin.web.work({ aweme_id: id }, request)
  if (!work.success) return blocked(work) ? denied : { status: 'id_only', id }
  const item = work.data?.aweme_detail
  if (!item) return { status: 'id_only', id }
  if (item.aweme_id !== id) return missing
  const images = list(item.images).map(x => urls(x.url_list, 1)[0])
  const video = item.video
  return pack(id, item.author?.nickname, item.desc, images.length ? images : video?.cover?.url_list,
    video?.play_addr?.url_list, video?.duration || item.duration)
}

async function kuaishou(client, id, code, request) {
  // v7 work takes a photoId. Never publish a different result or treat a bare code as a URL.
  if (code) id = code.replace(/^##|##$/g, '')
  if (!ids.kuaishou.test(id)) return missing
  const r = await client.kuaishou.work({ photoId: id }, request)
  if (!r.success) return blocked(r) ? denied : missing
  const photo = r.data?.photo
  if (photo?.photoId !== id) return missing
  return pack(id, photo.userName, photo.caption, photo.coverUrls, photo.mainMvUrls, photo.duration)
}

async function xiaohongshu(client, id, code, request, signed) {
  if (code || !ids.xiaohongshu.test(id)) return missing
  const r = await client.xiaohongshu.note({ note_id: id, xsec_token: signed }, request)
  if (!r.success) return blocked(r) ? denied : missing
  const note = list(r.data?.data?.items).map(x => x.note_card).find(n => n?.note_id === id)
  if (!note) return missing
  const streams = Object.values(note.video?.media?.stream || {}).flatMap(list)
  return pack(id, note.title || note.user?.nickname, note.desc,
    list(note.image_list).map(pic => pic.url_default || pic.url),
    streams.flatMap(stream => [stream.master_url, ...list(stream.backup_urls)]), note.video?.media?.video?.duration)
}

const actions = { douyin, kuaishou, xiaohongshu }
const validCode = /^(?:##[a-z0-9_-]{6,48}##|[^\s\w\u4e00-\u9fff][a-z0-9]{8,32}[^\sa-z0-9\u4e00-\u9fff]|[a-z0-9_-]{8,40})$/i
export function server(client = amagi({ debug: false, request: config })) {
  let active = 0
  return createServer({ requestTimeout: 4000, headersTimeout: 4000, maxHeaderSize: 4096 }, async (req, res) => {
    const send = (status, obj) => {
      res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' })
      res.end(JSON.stringify(obj))
    }
    if (req.method === 'GET' && req.url === '/health') return send(200, { status: 'ok' })
    const site = /^\/(douyin|kuaishou|xiaohongshu)\/resolve$/.exec(req.url)?.[1]
    if (!site || req.method !== 'POST') return send(404, missing)
    if (req.headers.origin || req.headers['content-type']?.split(';')[0] !== 'application/json')
      return send(415, denied)
    if (active >= 3) return send(429, { status: 'busy' })
    let body = ''
    try {
      for await (const chunk of req.setEncoding('utf8')) {
        if (body.length + chunk.length > 512) return send(413, denied)
        body += chunk
      }
      const obj = JSON.parse(body)
      const { code, id, xsec_token: signed } = obj
      const note = site === 'xiaohongshu'
      if (note && (code || typeof signed !== 'string' || !/^[a-z0-9_.~+=-]{1,768}$/i.test(signed)))
        return send(400, missing)
      if (Object.keys(obj).length !== (note ? 2 : 1) ||
          !(typeof code === 'string' && validCode.test(code) || typeof id === 'string' && ids[site].test(id)))
        return send(400, missing)
      if (active >= 3) return send(429, { status: 'busy' })
      active++
      try {
        const result = await actions[site](client, id, code, { signal: AbortSignal.timeout(7000) }, signed)
        return send(200, result)
      } catch {
        return send(503, { status: 'unavailable' })
      } finally {
        active--
      }
    } catch {
      return send(400, missing)
    }
  })
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) server().listen(18789, '127.0.0.1')
