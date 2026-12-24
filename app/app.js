// vsearch front end: a shuffled explore grid, text/image/tag search, a viewer,
// settings (k, threshold, max clips per video) and a MEGA import panel.
// No build step: plain ES modules served by FastAPI from app/.

const $ = (sel, root = document) => root.querySelector(sel)
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)]

/** Make an element: h('div', {class: 'x', onclick}, child, 'text', ...) */
function h(tag, attrs = {}, ...children) {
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

const SVG = 'http://www.w3.org/2000/svg'
function icon(name, cls = 'icon') {
  const svg = document.createElementNS(SVG, 'svg')
  svg.setAttribute('class', cls)
  svg.setAttribute('viewBox', '0 0 24 24')
  svg.setAttribute('aria-hidden', 'true')
  const use = document.createElementNS(SVG, 'use')
  use.setAttribute('href', `#i-${name}`)
  svg.append(use)
  return svg
}

function spinner() {
  const svg = document.createElementNS(SVG, 'svg')
  svg.setAttribute('class', 'spinner icon')
  svg.setAttribute('viewBox', '0 0 24 24')
  svg.innerHTML = '<path d="M12.4 3.6c4.6.2 8.1 4 7.9 8.6-.2 4.5-4 8.1-8.5 7.9"/>'
  return svg
}

async function api(path, opts = {}) {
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

function fmtTime(s) {
  s = Math.max(0, Math.round(s))
  const hh = Math.floor(s / 3600)
  const mm = Math.floor((s % 3600) / 60)
  const ss = String(s % 60).padStart(2, '0')
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${ss}` : `${mm}:${ss}`
}

let toastTimer
function toast(msg) {
  const el = $('#toast')
  el.textContent = msg
  el.hidden = false
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => (el.hidden = true), 3200)
}

// ---- settings -----------------------------------------------------------------------

const SETTINGS_KEY = 'vsearch.settings'
let defaults = { k: 100, threshold: 0.2, max_per_video: 3 }
let megaFolder = null

function getSettings() {
  try {
    return { ...defaults, ...JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}') }
  } catch {
    return { ...defaults }
  }
}
function saveSettings(s) {
  localStorage.setItem(SETTINGS_KEY, JSON.stringify(s))
}
function settingsQuery() {
  const s = getSettings()
  return new URLSearchParams({ k: s.k, threshold: s.threshold, max_per_video: s.max_per_video })
}

// ---- state --------------------------------------------------------------------------

const PAGE = 30
const state = {
  mode: 'home', // home | text | image | tag
  query: '',
  imageBlob: null,
  imageURL: null,
  items: [],
  rendered: 0,
  loading: false,
  error: null,
  hits: 0,
  home: { seed: 0, items: [], next: 0, total: null },
  token: 0, // bumps on every new view, so stale responses are dropped
}

// ---- grid ---------------------------------------------------------------------------

const grid = $('#grid')

function resetGrid() {
  grid.replaceChildren()
  state.rendered = 0
}

// Blocks of five: the first tile of each block is tall (two rows), on the right for even
// blocks and on the left for odd ones. A block with fewer than three tiles has no tall one,
// or it would have no squares to give its rows a height.
function fixBlock(block) {
  const first = block.firstElementChild
  if (first) first.classList.toggle('tall', block.children.length >= 3)
}

function renderMore(count = PAGE) {
  const end = Math.min(state.items.length, state.rendered + count)
  for (let i = state.rendered; i < end; i++) {
    const b = Math.floor(i / 5)
    let block = grid.children[b]
    if (!block) {
      block = h('div', { class: `block${b % 2 ? ' flip' : ''}` })
      grid.append(block)
    }
    block.append(tile(state.items[i], i))
    fixBlock(block)
  }
  state.rendered = end
}

function tile(item, index) {
  const img = h('img', { alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' })
  const el = h(
    'button',
    {
      class: 'tile',
      type: 'button',
      'aria-label': `${item.name}${item.kind === 'clip' ? ` at ${fmtTime(item.start)}` : ''}`,
      style: `animation-delay:${(index % PAGE) * 18}ms`,
      onclick: () => openViewer(index),
    },
    img,
    item.kind !== 'image' ? h('span', { class: 'tile-badge' }, icon(item.kind === 'clip' ? 'clip' : 'film')) : null,
    h(
      'span',
      { class: 'tile-over' },
      h('span', { class: 'name' }, item.name),
      h(
        'span',
        { class: 'meta' },
        item.score != null ? h('span', {}, `★ ${item.score.toFixed(2)}`) : null,
        item.kind === 'clip' ? h('span', {}, `${fmtTime(item.start)}–${fmtTime(item.end)}`) : null,
        item.kind === 'video' ? h('span', {}, `full video · ${fmtTime(item.end)}`) : null,
        item.kind === 'image' ? h('span', {}, 'photo') : null,
      ),
    ),
  )
  img.addEventListener('load', () => img.classList.add('loaded'))
  img.addEventListener('error', () => el.classList.add('broken'))
  img.src = `/api/thumb/${item.id}`

  // hover preview: play the clip muted, like the explore page does
  if (item.kind !== 'image' && item.playable) {
    let timer, video
    el.addEventListener('pointerenter', (e) => {
      if (e.pointerType === 'touch') return
      timer = setTimeout(() => {
        video = h('video', { muted: true, playsinline: true, preload: 'auto' })
        video.muted = true
        video.src = `/api/media/${item.id}#t=${item.start}`
        const end = item.kind === 'clip' ? item.end : item.start + 15
        video.addEventListener('timeupdate', () => {
          if (video.currentTime >= end) video.currentTime = item.start
        })
        video.addEventListener('playing', () => video.classList.add('playing'))
        video.addEventListener('error', () => video.remove())
        el.insertBefore(video, img.nextSibling)
        video.play().catch(() => {})
      }, 350)
    })
    el.addEventListener('pointerleave', () => {
      clearTimeout(timer)
      if (video) {
        video.pause()
        video.removeAttribute('src')
        video.load()
        video.remove()
        video = null
      }
    })
  }
  return el
}

// ---- status line (loading / empty / errors) -------------------------------------

function setStatus(...nodes) {
  $('#status').replaceChildren(...nodes)
}

function renderStatus() {
  if (state.loading) return setStatus(spinner())
  if (state.error) {
    return setStatus(
      h('span', { class: 'hand' }, 'something broke'),
      h('span', {}, state.error),
    )
  }
  if (state.items.length) {
    const done = state.rendered >= state.items.length && (state.mode !== 'home' || state.home.next == null)
    return setStatus(done && state.items.length > 10 ? h('span', { class: 'hand' }, "that's everything") : '')
  }
  if (state.mode === 'home') {
    return setStatus(
      h('span', { class: 'hand' }, 'nothing here yet'),
      h('span', {}, 'import a MEGA folder and your clips will show up here.'),
      h('br'),
      h('button', { class: 'sketch-btn', type: 'button', onclick: openImport }, icon('import', 'icon sm'), 'import from mega'),
    )
  }
  const s = getSettings()
  return setStatus(
    h('span', { class: 'hand' }, 'no matches'),
    h(
      'span',
      {},
      state.mode === 'tag'
        ? 'no files have all of those tags.'
        : `${state.hits} hit${state.hits === 1 ? '' : 's'} scored under ${Number(s.threshold).toFixed(2)}. try lowering the threshold.`,
    ),
    h('br'),
    state.mode !== 'tag'
      ? h('button', { class: 'sketch-btn', type: 'button', onclick: openSettings }, icon('settings', 'icon sm'), 'settings')
      : null,
  )
}

// ---- views: home feed and search results ---------------------------------------

function setActiveNav(name) {
  $$('[data-nav]').forEach((b) => b.classList.toggle('active', b.dataset.nav === name))
}

function renderHead() {
  const head = $('#results-head')
  if (state.mode === 'home') {
    head.hidden = true
    return
  }
  const s = getSettings()
  let title
  if (state.mode === 'image') title = 'results for your image'
  else if (state.mode === 'tag') title = state.query
  else title = `“${state.query}”`
  const sub =
    state.loading
      ? 'searching…'
      : state.mode === 'tag'
        ? `${state.items.length} file${state.items.length === 1 ? '' : 's'} tagged`
        : `${state.items.length} shown from ${state.hits} hit${state.hits === 1 ? '' : 's'} · k ${s.k} · ≥ ${Number(s.threshold).toFixed(2)} · ${s.max_per_video} per video`
  head.replaceChildren(
    state.mode === 'image' && state.imageURL ? h('img', { class: 'query-img', src: state.imageURL, alt: 'query image' }) : null,
    h('div', { class: 'titles' }, h('h1', {}, title), h('p', { class: 'muted' }, sub)),
    h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Clear search', title: 'back to the feed', onclick: () => goHome() }, icon('x')),
  )
  head.className = 'results-head hand-rule-b'
  head.hidden = false
}

async function loadFeed() {
  const home = state.home
  if (home.next == null || state.loading) return
  const token = state.token
  state.loading = true
  renderStatus()
  try {
    const page = await api(`/api/feed?seed=${home.seed}&offset=${home.next}&limit=${PAGE}`)
    if (token !== state.token) return
    home.items.push(...page.items)
    home.next = page.next
    home.total = page.total
    state.error = null
  } catch (e) {
    if (token === state.token) state.error = e.message
  } finally {
    if (token === state.token) {
      state.loading = false
      renderMore(state.items.length - state.rendered)
      renderStatus()
    }
  }
}

function goHome({ reshuffle = false, push = true } = {}) {
  state.token++
  closeDrawer()
  if (reshuffle || state.home.total === null) {
    state.home = { seed: Math.floor(Math.random() * 2 ** 31), items: [], next: 0, total: null }
  }
  state.mode = 'home'
  state.query = ''
  state.items = state.home.items // shared, so feed pages land in both
  state.loading = false
  state.error = null
  resetGrid()
  renderHead()
  setActiveNav('home')
  if (push && location.search) history.pushState({}, '', '/')
  window.scrollTo({ top: 0 })
  renderMore(state.items.length)
  if (!state.items.length) loadFeed()
  else renderStatus()
}

async function runSearch(kind, value, { push = true } = {}) {
  const token = ++state.token
  closeDrawer()
  state.mode = kind
  state.items = []
  state.hits = 0
  state.error = null
  state.loading = true
  if (kind === 'image') {
    if (state.imageURL && state.imageBlob !== value) URL.revokeObjectURL(state.imageURL)
    if (state.imageBlob !== value) state.imageURL = URL.createObjectURL(value)
    state.imageBlob = value
    state.query = ''
  } else {
    state.query = value
    addRecent(value)
  }
  resetGrid()
  renderHead()
  renderStatus()
  setActiveNav('search')
  window.scrollTo({ top: 0 })
  if (push) {
    const url = kind === 'image' ? '/?image' : `/?q=${encodeURIComponent(value)}`
    history.pushState({}, '', url)
  }

  try {
    const qs = settingsQuery()
    let res
    if (kind === 'image') {
      res = await api(`/api/search/image?${qs}`, {
        method: 'POST',
        headers: { 'Content-Type': value.type || 'application/octet-stream' },
        body: value,
      })
    } else {
      qs.set('q', value)
      res = await api(`/api/search?${qs}`)
      if (res.tags) state.mode = 'tag'
    }
    if (token !== state.token) return
    state.items = res.items
    state.hits = res.hits
  } catch (e) {
    if (token !== state.token) return
    state.error = e.message
  }
  state.loading = false
  renderHead()
  renderMore()
  renderStatus()
}

function searchText(q) {
  q = q.trim()
  if (q) runSearch('text', q)
}

function searchImage(file) {
  if (!file || !file.type.startsWith('image/')) {
    toast("that doesn't look like an image")
    return
  }
  runSearch('image', file)
}

// rerun the current search, e.g. after the settings change
function rerun() {
  if (state.mode === 'image' && state.imageBlob) runSearch('image', state.imageBlob, { push: false })
  else if (state.mode === 'text' || state.mode === 'tag') runSearch('text', state.query, { push: false })
}

// infinite scroll
new IntersectionObserver(
  (entries) => {
    if (!entries[0].isIntersecting) return
    if (state.rendered < state.items.length) {
      renderMore()
      renderStatus()
    } else if (state.mode === 'home') {
      loadFeed()
    }
  },
  { rootMargin: '900px 0px' },
).observe($('#sentinel'))

// ---- search drawer ----------------------------------------------------------------

const drawer = $('#drawer')
const RECENT_KEY = 'vsearch.recent'

function openDrawer() {
  drawer.hidden = false
  $('#drawer-scrim').hidden = false
  renderRecents()
  setActiveNav('search')
  const input = $('#search-input')
  input.value = state.mode === 'text' ? state.query : ''
  setTimeout(() => input.focus(), 30)
}
function closeDrawer() {
  if (drawer.hidden) return
  drawer.hidden = true
  $('#drawer-scrim').hidden = true
  setActiveNav(state.mode === 'home' ? 'home' : 'search')
}

function getRecents() {
  try {
    return JSON.parse(localStorage.getItem(RECENT_KEY) || '[]')
  } catch {
    return []
  }
}
function addRecent(q) {
  const list = [q, ...getRecents().filter((r) => r !== q)].slice(0, 15)
  localStorage.setItem(RECENT_KEY, JSON.stringify(list))
}
function renderRecents() {
  const list = getRecents()
  const ul = $('#recent-list')
  $('#clear-recents').hidden = !list.length
  if (!list.length) {
    ul.replaceChildren(h('li', { class: 'empty' }, 'no recent searches.'))
    return
  }
  ul.replaceChildren(
    ...list.map((q) =>
      h(
        'li',
        {},
        h('button', { type: 'button', onclick: () => searchText(q) }, icon('clock', 'icon sm'), h('span', {}, q)),
        h(
          'button',
          {
            class: 'icon-btn',
            type: 'button',
            'aria-label': `Remove ${q}`,
            onclick: () => {
              localStorage.setItem(RECENT_KEY, JSON.stringify(getRecents().filter((r) => r !== q)))
              renderRecents()
            },
          },
          icon('x'),
        ),
      ),
    ),
  )
}

$('#search-form').addEventListener('submit', (e) => {
  e.preventDefault()
  searchText($('#search-input').value)
})
$('#clear-recents').addEventListener('click', () => {
  localStorage.removeItem(RECENT_KEY)
  renderRecents()
})
$('[data-close-drawer]').addEventListener('click', closeDrawer)
$('#drawer-scrim').addEventListener('click', closeDrawer)
$('#image-input').addEventListener('change', (e) => {
  const file = e.target.files[0]
  e.target.value = ''
  if (file) searchImage(file)
})

const dropzone = $('#dropzone')
dropzone.addEventListener('dragover', (e) => {
  e.preventDefault()
  dropzone.classList.add('over')
})
dropzone.addEventListener('dragleave', () => dropzone.classList.remove('over'))
dropzone.addEventListener('drop', (e) => {
  e.preventDefault()
  dropzone.classList.remove('over')
  searchImage(e.dataTransfer.files[0])
})

// dropping an image anywhere, or pasting one, searches with it
document.addEventListener('dragover', (e) => {
  if (e.dataTransfer?.types.includes('Files')) e.preventDefault()
})
document.addEventListener('drop', (e) => {
  if (e.defaultPrevented || !e.dataTransfer?.files.length) return
  e.preventDefault()
  searchImage(e.dataTransfer.files[0])
})
document.addEventListener('paste', (e) => {
  const file = [...(e.clipboardData?.files || [])].find((f) => f.type.startsWith('image/'))
  if (file && !document.querySelector('dialog[open]')) {
    e.preventDefault()
    searchImage(file)
  }
})

// ---- viewer -------------------------------------------------------------------------

const viewer = $('#viewer')
let viewerIndex = -1
let loopClip = true

function openViewer(index) {
  viewerIndex = index
  loopClip = true
  renderViewer()
  if (!viewer.open) viewer.showModal()
}

function stopViewerMedia() {
  const v = $('video', viewer)
  if (v) {
    v.pause()
    v.removeAttribute('src')
    v.load()
  }
}

function renderViewer() {
  stopViewerMedia()
  const item = state.items[viewerIndex]
  if (!item) return
  const mediaURL = `/api/media/${item.id}`
  const box = $('#viewer-media')

  if (item.kind === 'image') {
    box.replaceChildren(h('img', { src: mediaURL, alt: item.name }))
  } else {
    const video = h('video', { controls: true, playsinline: true, autoplay: true, poster: `/api/thumb/${item.id}` })
    const clip = item.kind === 'clip'
    video.addEventListener('loadedmetadata', () => {
      if (item.start > 0) video.currentTime = item.start
    })
    video.addEventListener('timeupdate', () => {
      if (clip && loopClip && video.currentTime >= item.end) {
        video.currentTime = item.start
        video.play().catch(() => {})
      }
    })
    video.addEventListener('error', () => {
      box.replaceChildren(
        h('img', { src: `/api/thumb/${item.id}`, alt: item.name }),
        h(
          'div',
          { class: 'unplayable' },
          `your browser can't play this ${item.name.split('.').pop()} file. `,
          h('a', { href: mediaURL, target: '_blank', rel: 'noopener' }, 'download the original'),
        ),
      )
    })
    video.src = mediaURL
    box.replaceChildren(video)
    video.play().catch(() => {
      // autoplay with sound can be blocked; muted is always allowed
      video.muted = true
      video.play().catch(() => {})
    })
  }

  const facts = [
    h('span', { class: 'pill' }, item.kind === 'clip' ? 'clip' : item.kind === 'video' ? 'full video' : 'photo'),
    item.kind === 'clip' ? h('span', { class: 'pill' }, `${fmtTime(item.start)} – ${fmtTime(item.end)}`) : null,
    item.kind === 'video' ? h('span', { class: 'pill' }, fmtTime(item.end)) : null,
    item.score != null ? h('span', { class: 'pill' }, `match ${item.score.toFixed(3)}`) : null,
  ]

  const loopBtn =
    item.kind === 'clip'
      ? h(
          'button',
          {
            class: 'sketch-btn',
            type: 'button',
            onclick: (e) => {
              loopClip = !loopClip
              e.currentTarget.textContent = loopClip ? 'play past the clip' : 'loop the clip'
              const v = $('video', viewer)
              if (loopClip && v && (v.currentTime < item.start || v.currentTime > item.end)) v.currentTime = item.start
            },
          },
          'play past the clip',
        )
      : null

  $('#viewer-info').replaceChildren(
    h('section', { class: 'title hand-rule-b' }, h('h2', {}, item.name), h('p', { class: 'folder' }, item.folder)),
    h('section', {}, h('div', { class: 'facts' }, facts)),
    item.tags.length
      ? h(
          'section',
          {},
          h('h3', {}, 'tags'),
          h(
            'div',
            { class: 'tags' },
            item.tags.map((t) =>
              h('button', { type: 'button', onclick: () => { viewer.close(); searchText(`#${t}`) } }, `#${t}`),
            ),
          ),
        )
      : null,
    item.transcript
      ? h('section', {}, h('h3', {}, item.kind === 'video' ? 'transcript' : 'said in this clip'), h('p', { class: 'transcript' }, item.transcript))
      : null,
    h(
      'section',
      { class: 'viewer-actions' },
      loopBtn,
      h('a', { class: 'sketch-btn', href: mediaURL, target: '_blank', rel: 'noopener' }, 'open original'),
      h(
        'button',
        {
          class: 'sketch-btn',
          type: 'button',
          onclick: () => navigator.clipboard?.writeText(item.path).then(() => toast('path copied'), () => toast(item.path)),
        },
        'copy path',
      ),
    ),
  )

  $('#viewer-prev').disabled = viewerIndex <= 0
  $('#viewer-next').disabled = viewerIndex >= state.items.length - 1 && !(state.mode === 'home' && state.home.next != null)
}

async function stepViewer(delta) {
  const next = viewerIndex + delta
  if (next < 0) return
  if (next >= state.items.length) {
    if (state.mode !== 'home' || state.home.next == null) return
    await loadFeed()
    if (next >= state.items.length) return
  }
  // keep the grid in step, so closing the viewer lands near the current tile
  if (next >= state.rendered) renderMore(next - state.rendered + PAGE)
  viewerIndex = next
  loopClip = true
  renderViewer()
}

$('#viewer-prev').addEventListener('click', () => stepViewer(-1))
$('#viewer-next').addEventListener('click', () => stepViewer(1))
viewer.addEventListener('click', (e) => {
  if (e.target === viewer || e.target.closest('[data-close]')) viewer.close()
})
viewer.addEventListener('close', () => {
  stopViewerMedia()
  $('#viewer-media').replaceChildren()
  const tileEl = $$('.tile', grid)[viewerIndex]
  tileEl?.scrollIntoView({ block: 'nearest' })
  tileEl?.focus({ preventScroll: true })
})
document.addEventListener('keydown', (e) => {
  if (!viewer.open) {
    if (e.key === 'Escape' && !drawer.hidden) closeDrawer()
    if (e.key === '/' && !e.target.closest('input, textarea') && !document.querySelector('dialog[open]')) {
      e.preventDefault()
      openDrawer()
    }
    return
  }
  if (e.target.closest('input, video')) return
  if (e.key === 'ArrowLeft') stepViewer(-1)
  if (e.key === 'ArrowRight') stepViewer(1)
})

// ---- settings dialog --------------------------------------------------------------

const settingsDlg = $('#settings')
const FIELDS = [
  ['k', '#set-k', parseInt],
  ['threshold', '#set-threshold', parseFloat],
  ['max_per_video', '#set-per-video', parseInt],
]
let settingsOnOpen = ''

function fillSettings() {
  const s = getSettings()
  for (const [key, sel] of FIELDS) {
    $(sel).value = s[key]
    $(`${sel}-range`).value = s[key]
  }
}

for (const [key, sel, parse] of FIELDS) {
  const num = $(sel)
  const range = $(`${sel}-range`)
  const commit = (raw) => {
    const v = parse(raw)
    if (Number.isNaN(v)) return
    const min = parseFloat(num.min)
    const max = parseFloat(num.max)
    const clamped = Math.min(max, Math.max(min, v))
    saveSettings({ ...getSettings(), [key]: clamped })
    return clamped
  }
  range.addEventListener('input', () => {
    num.value = range.value
    commit(range.value)
  })
  num.addEventListener('input', () => {
    const v = commit(num.value)
    if (v != null) range.value = v
  })
  num.addEventListener('change', () => fillSettings())
}

function openSettings() {
  fillSettings()
  settingsOnOpen = JSON.stringify(getSettings())
  $('#reindex-status').textContent = ''
  settingsDlg.showModal()
}
settingsDlg.addEventListener('close', () => {
  if (JSON.stringify(getSettings()) !== settingsOnOpen) rerun()
})
settingsDlg.addEventListener('click', (e) => {
  if (e.target === settingsDlg || e.target.closest('[data-close]')) settingsDlg.close()
})
$('#reset-settings').addEventListener('click', () => {
  localStorage.removeItem(SETTINGS_KEY)
  fillSettings()
})
$('#reindex').addEventListener('click', async (e) => {
  const btn = e.currentTarget
  const status = $('#reindex-status')
  btn.disabled = true
  status.textContent = 'rebuilding…'
  try {
    await api('/api/reindex', { method: 'POST' })
    status.textContent = 'done'
  } catch (err) {
    status.textContent = `failed: ${err.message}`
  } finally {
    btn.disabled = false
  }
})

// ---- import dialog ----------------------------------------------------------------

const importDlg = $('#import')
const FOLDER_KEY = 'vsearch.importFolder'
let importNext = 0
let importState = 'idle'
let pollTimer = null

function setImportState(s) {
  const was = importState
  importState = s
  const active = s === 'running' || s === 'indexing'
  const pill = $('#import-state')
  pill.textContent = s
  pill.className = `pill ${s}`
  $('#import-start').disabled = active
  $('#import-cancel').hidden = s !== 'running'
  $('#import-folder').disabled = active
  $('#import-limit').disabled = active
  $$('.busy-dot').forEach((d) => (d.hidden = !active))

  if ((was === 'running' || was === 'indexing') && !active) {
    toast(s === 'done' ? 'import finished' : s === 'cancelled' ? 'import cancelled' : 'import finished with errors')
    // show the new clips if the feed was empty; otherwise leave the user's feed alone
    if (state.mode === 'home' && !state.items.length) goHome({ reshuffle: true, push: false })
    else state.home.total = null // the next visit home reshuffles with everything
  }
}

async function pollImport() {
  clearTimeout(pollTimer)
  try {
    const st = await api(`/api/import?since=${importNext}`)
    const log = $('#import-log')
    if (st.lines.length) {
      const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40
      if (importNext === 0 || st.next - st.lines.length > importNext) log.textContent = ''
      log.textContent += st.lines.join('\n') + '\n'
      if (atBottom) log.scrollTop = log.scrollHeight
    }
    importNext = st.next
    setImportState(st.state)
    if (st.state === 'running' || st.state === 'indexing') pollTimer = setTimeout(pollImport, 1500)
  } catch (e) {
    pollTimer = setTimeout(pollImport, 5000)
  }
}

function openImport() {
  const folder = $('#import-folder')
  if (!folder.value) folder.value = localStorage.getItem(FOLDER_KEY) || megaFolder || ''
  importDlg.showModal()
  pollImport()
}

importDlg.addEventListener('click', (e) => {
  if (e.target === importDlg || e.target.closest('[data-close]')) importDlg.close()
})
$('#import-form').addEventListener('submit', async (e) => {
  e.preventDefault()
  const folder = $('#import-folder').value.trim()
  const limit = parseInt($('#import-limit').value) || null
  if (!folder) return
  localStorage.setItem(FOLDER_KEY, folder)
  try {
    $('#import-log').textContent = ''
    importNext = 0
    const st = await api('/api/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder, limit }),
    })
    setImportState(st.state)
    pollImport()
  } catch (err) {
    toast(err.message)
  }
})
$('#import-cancel').addEventListener('click', async () => {
  try {
    await api('/api/import/cancel', { method: 'POST' })
    pollImport()
  } catch (err) {
    toast(err.message)
  }
})

// ---- chrome: nav, theme switch, title burst --------------------------------------

for (const el of $$('[data-nav]')) {
  el.addEventListener('click', (e) => {
    e.preventDefault()
    const nav = el.dataset.nav
    if (nav === 'home') goHome({ reshuffle: state.mode === 'home' })
    else if (nav === 'search') drawer.hidden ? openDrawer() : closeDrawer()
    else if (nav === 'import') openImport()
    else if (nav === 'settings') openSettings()
  })
}
$$('.nav-item[data-nav="home"]').forEach((b) => (b.title = 'click again to reshuffle'))

// <use> can't be styled from outside, and the switch animates its parts: inline it
const switchSymbol = $('#i-switch')
for (const btn of $$('.theme-switch')) {
  $('svg', btn).innerHTML = switchSymbol.innerHTML
  btn.setAttribute('aria-checked', document.documentElement.classList.contains('dark'))
  btn.addEventListener('click', () => {
    const dark = !document.documentElement.classList.contains('dark')
    document.documentElement.classList.toggle('dark', dark)
    localStorage.setItem('vsearch.theme', dark ? 'dark' : 'light')
    $$('.theme-switch').forEach((b) => {
      b.classList.add('is-animated')
      b.setAttribute('aria-checked', dark)
    })
  })
}

// hand-drawn lines that flicker around the title on hover (from the blog's HeaderTitle)
const LINES = [
  [0, 50, -0.75, 0, 180], [0, 0, -0.55, -0.2, -155], [0, 100, -0.55, 0.2, 155],
  [100, 50, 0.75, 0, 0], [100, 0, 0.55, -0.2, -25], [100, 100, 0.55, 0.2, 25],
  [18, 0, 0, -0.38, -105], [40, 0, 0, -0.46, -95], [62, 0, 0, -0.46, -85], [84, 0, 0, -0.38, -75],
  [18, 100, 0, 0.38, 105], [40, 100, 0, 0.46, 95], [62, 100, 0, 0.46, 85], [84, 100, 0, 0.38, 75],
]
const STROKES = [
  'M2 8 C 7 6.5, 12 9.5, 20 7',
  'M3 7 C 8 8.8, 13 5.8, 18 7.6',
  'M2 7.5 C 6 9.2, 14 6, 21 8',
  'M4 8.2 C 9 6.4, 12 8.6, 17 6.8',
]
for (const title of $$('.burst')) {
  const lines = title.classList.contains('brand-mini') ? LINES.filter((_, i) => i < 6) : LINES
  lines.forEach(([x, y, dx, dy, a], i) => {
    const svg = document.createElementNS(SVG, 'svg')
    svg.setAttribute('class', 'burst-arrow')
    svg.setAttribute('viewBox', '0 0 24 15')
    svg.setAttribute('aria-hidden', 'true')
    svg.style.left = `calc(${x}% + ${dx}em)`
    svg.style.top = `calc(${y}% + ${dy}em)`
    svg.style.setProperty('--a', `${a}deg`)
    svg.innerHTML = `<path d="${STROKES[i % STROKES.length]}"/>`
    title.append(svg)
  })
}

// ---- start --------------------------------------------------------------------------

function route({ push = false } = {}) {
  const params = new URLSearchParams(location.search)
  const q = params.get('q')
  if (q) runSearch('text', q, { push })
  else if (params.has('image') && state.imageBlob) runSearch('image', state.imageBlob, { push })
  else goHome({ push })
}
window.addEventListener('popstate', () => route())

;(async () => {
  try {
    const cfg = await api('/api/config')
    defaults = cfg.defaults
    megaFolder = cfg.mega_folder
  } catch {}
  route()
  // pick up an import that was started earlier (or from another tab)
  pollImport()
})()
