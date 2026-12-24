// Small helpers shared by the other modules.

export const $ = (sel, root = document) => root.querySelector(sel)
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)]

/** Make an element: h('div', {class: 'x', onclick}, child, 'text', ...) */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag)
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v)
    else if (k === 'class') el.className = v
    else el.setAttribute(k, v === true ? '' : v)
  }
  for (const c of children.flat()) if (c != null && c !== false) el.append(c)
  return el
}

/** el.replaceChildren(...nodes), skipping null/false/'' (which the native one would print). */
export function fill(el, ...nodes) {
  el.replaceChildren(...nodes.flat().filter((n) => n != null && n !== false && n !== ''))
  return el
}

export const SVG = 'http://www.w3.org/2000/svg'

export function icon(name, cls = 'icon') {
  const svg = document.createElementNS(SVG, 'svg')
  svg.setAttribute('class', cls)
  svg.setAttribute('viewBox', '0 0 24 24')
  svg.setAttribute('aria-hidden', 'true')
  const use = document.createElementNS(SVG, 'use')
  use.setAttribute('href', `#i-${name}`)
  svg.append(use)
  return svg
}

export function spinner() {
  const svg = document.createElementNS(SVG, 'svg')
  svg.setAttribute('class', 'spinner icon')
  svg.setAttribute('viewBox', '0 0 24 24')
  svg.innerHTML = '<path d="M12.4 3.6c4.6.2 8.1 4 7.9 8.6-.2 4.5-4 8.1-8.5 7.9"/>'
  return svg
}

export async function api(path, opts = {}) {
  if (opts.json !== undefined) {
    opts = {
      ...opts,
      method: opts.method || 'POST',
      headers: { 'Content-Type': 'application/json', ...opts.headers },
      body: JSON.stringify(opts.json),
    }
  }
  const res = await fetch(path, opts)
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
    } catch {}
    throw new Error(detail || `HTTP ${res.status}`)
  }
  return res.json()
}

export function fmtTime(s) {
  s = Math.max(0, Math.round(s))
  const hh = Math.floor(s / 3600)
  const mm = Math.floor((s % 3600) / 60)
  const ss = String(s % 60).padStart(2, '0')
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${ss}` : `${mm}:${ss}`
}

export function fmtBytes(n) {
  if (n == null) return '?'
  for (const unit of ['B', 'KB', 'MB', 'GB']) {
    if (n < 1024 || unit === 'GB') return unit === 'B' ? `${n} B` : `${n.toFixed(1)} ${unit}`
    n /= 1024
  }
}

let toastTimer
export function toast(msg) {
  const el = $('#toast')
  el.textContent = msg
  el.hidden = false
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => (el.hidden = true), 3200)
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    toast('copied')
  } catch {
    // the clipboard API needs https; show it so it can be copied by hand
    toast(text)
  }
}

/** Whether the item's original can be played or shown without downloading it first. */
export const isLocal = (item) => !item.remote || item.local

/** Whether it can be opened right away: on disk, or a video that plays while it loads from MEGA. */
export const canOpen = (item) => isLocal(item) || Boolean(item.stream)

/**
 * Make sure a MEGA file is on disk, downloading it if needed.
 * onProgress gets {state, bytes, size}. Resolves true once it's there, false if it failed.
 */
export async function ensureLocal(item, onProgress = () => {}) {
  if (isLocal(item)) return true
  const ref = { handle: item.handle, path: item.path }
  let st = await api('/api/mega/fetch', { json: { ...ref, size: item.size ?? null } })
  let wait = 150 // a photo is often there in a moment; a video takes longer
  while (st.state === 'queued' || st.state === 'downloading') {
    onProgress(st)
    await new Promise((r) => setTimeout(r, wait))
    wait = Math.min(700, wait * 1.3)
    st = await api(`/api/mega/fetch?${new URLSearchParams(ref)}`)
  }
  onProgress(st)
  if (st.state === 'done') {
    item.local = true
    return true
  }
  return false
}

/** "downloading from mega · 12.0 MB / 300.0 MB" */
export function progressText(st) {
  if (st.state === 'queued') return 'waiting to download from mega…'
  if (st.state === 'failed') return `download failed: ${st.error || 'unknown error'}`
  if (st.state === 'done') return 'downloaded'
  return `downloading from mega · ${fmtBytes(st.bytes)}${st.size ? ` / ${fmtBytes(st.size)}` : ''}`
}

/**
 * Play a clip from start to end on a loop; returns a function that turns looping on/off.
 * onLeave is called when someone seeks out of the clip while it's looping.
 */
export function loopClip(video, item, onLeave = () => {}) {
  let looping = item.kind === 'clip'
  video.addEventListener('loadedmetadata', () => {
    if (item.start > 0) video.currentTime = item.start
  })
  video.addEventListener('timeupdate', () => {
    if (looping && video.currentTime >= item.end) {
      video.currentTime = item.start
      video.play().catch(() => {})
    }
  })
  video.addEventListener('seeking', () => {
    const t = video.currentTime
    if (looping && (t < item.start - 0.5 || t > item.end + 0.5)) onLeave()
  })
  return (on) => {
    looping = on && item.kind === 'clip'
    if (looping && (video.currentTime < item.start || video.currentTime > item.end)) video.currentTime = item.start
  }
}

export function stopVideo(video) {
  if (!video) return
  video.pause()
  video.removeAttribute('src')
  video.load()
}
