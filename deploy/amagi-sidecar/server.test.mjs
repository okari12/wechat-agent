import { test } from 'node:test'
import assert from 'node:assert/strict'
import { once } from 'node:events'
import amagi from '@ikenxuan/amagi'
import { server } from './server.mjs'

const id = '7123456789012345678'
const code = 'ˇt7Ped3cw76ub9Š'
const photo = '3x9abcd56789'

async function local(t, client) {
  const app = server(client)
  app.listen(0, '127.0.0.1')
  await once(app, 'listening')
  t.after(() => app.close())
  const base = 'http://127.0.0.1:' + app.address().port
  return async (path, payload) => {
    const res = await fetch(base + path, payload && {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(payload)
    })
    return [res.status, await res.json()]
  }
}

test('pinned SDK methods, no external transport, only normalized media returned', async t => {
  let requests = 0
  const client = amagi({ request: { adapter: async config => {
    requests++
    const path = new URL(config.url, config.baseURL).pathname
    const data = path.startsWith('/rest/') ? { result: 1, photo: {
      photoId: photo, caption: '猫', mainMvUrls: [{ url: 'https://v.example/movie.mp4' }]
    }} : path.includes('/aweme/detail') ? { status_code: 0, aweme_detail: {
      aweme_id: id, desc: '山川', video: { duration: 4200, play_addr: { url_list: ['https://v.example/m.mp4'] } }
    }} : { status_code: 0, data: { schema: 'aweme://aweme/detail?item_id=' + id, share_user_info: 'private' } }
    return { data, status: 200, headers: {}, config }
  } } })
  const call = await local(t, client)
  assert.deepEqual(await call('/health'), [200, {status:'ok'}])
  assert.deepEqual(await call('/douyin/resolve', {code}), [200, {
    status: 'ok', id, title: '', text: '山川', duration: 4.2, images: [], videos: ['https://v.example/m.mp4']
  }])
  const [, ks] = await call('/kuaishou/resolve', {code:'##'+photo+'##'})
  assert.equal(ks.id, photo)
  assert.equal(ks.videos[0], 'https://v.example/movie.mp4')
  for (const bad of [{url:'http://localhost'}, {id, code}, {id, headers:{}}, {id:'http://localhost'}]) {
    assert.equal((await call('/douyin/resolve', bad))[0], 400)
  }
  assert.equal(requests, 3)
})

test('strict work binding, no login fallback or raw exceptions', async t => {
  const note = 'a'.repeat(24)
  const call = await local(t, {
    douyin: {
      app: { shareCarrierParse: async () => ({success:true, data:{data:{schema:'aweme://aweme/detail/'+id}}}) },
      web: { work: async () => ({success:true, data:{aweme_detail:{aweme_id:'123'}}}) }
    },
    kuaishou: {work: async () => {throw Error('private')}} ,
    xiaohongshu: {note: async () => ({success:true, data:{data:{items:[{
      note_card:{note_id:note, desc:'文字', image_list:[{url_default:'https://img.example/p.jpg'}]}
    }]}}})}
  })
  assert.deepEqual(await call('/douyin/resolve', {code}), [200, {status:'not_found'}])
  assert.deepEqual(await call('/kuaishou/resolve', {id:photo}), [503, {status:'unavailable'}])
  const [, post] = await call('/xiaohongshu/resolve', {id:note, xsec_token:'fixture'})
  assert.deepEqual(post.images, ['https://img.example/p.jpg'])
  assert.equal(post.text, '文字')
})
