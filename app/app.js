// vsearch front end: a shuffled explore grid, text/image/tag search, a MEGA folder explorer,
// a viewer with tag and caption editing, a swipe view, settings and the MEGA import panel.
// No build step: plain ES modules served by FastAPI from app/.

import { metaEditor } from './meta.js'
import { holdToFastForward } from './player.js'
import { openSwipe, pauseSwipe, swipeOpen } from './swipe.js'
import { lazyThumb, setThumbList } from './thumbs.js'
import {
  $,
  $$,
  SVG,
  api,
  copyText,
  canOpen,
  ensureLocal,
  fill,
  fmtBytes,
  fmtTime,
  h,
  icon,
  isLocal,
  loopClip,
  progressText,
  spinner,
  stopVideo,
  toast,
} from './util.js'

const isPhone = () => matchMedia('(max-width: 767px)').matches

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
  mode: 'home', // home | text | image | tag | mega
  query: '',
  imageBlob: null,
  imageURL: null,
  items: [],
  rendered: 0,
  loading: false,
  error: null,
  hits: 0,
  home: { seed: 0, items: [], next: 0, total: null },
  mega: { path: '/', parent: null, folders: [], other: 0 },
  token: 0, // bumps on every new view, so stale responses are dropped
}

// ---- grid ---------------------------------------------------------------------------

const grid = $('#grid')

function resetGrid() {
  fill(grid)
  fill($('#folders'))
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
  const added = end > state.rendered
  state.rendered = end
  $('#swipe-fab').hidden = !state.items.length
  if (added) watchEnd()
}

function kindLabel(item) {
  if (item.kind === 'clip') return `${fmtTime(item.start)}–${fmtTime(item.end)}`
  if (item.kind === 'video') return item.end ? `full video · ${fmtTime(item.end)}` : 'video'
  return 'photo'
}

function tile(item, index) {
  const img = h('img', { alt: '', decoding: 'async', draggable: 'false' })
  const notIndexed = item.remote && item.status !== 'done'
  const el = h(
    'button',
    {
      class: 'tile',
      type: 'button',
      'data-name': item.name,
      'aria-label': `${item.name}${item.kind === 'clip' ? ` at ${fmtTime(item.start)}` : ''}`,
      style: `animation-delay:${(index % PAGE) * 18}ms`,
      onclick: () => (isPhone() ? openSwipeAt(index) : openViewer(index)),
    },
    img,
    item.kind !== 'image' ? h('span', { class: 'tile-badge' }, icon(item.kind === 'clip' ? 'clip' : 'film')) : null,
    state.mode === 'mega' && notIndexed
      ? h('span', { class: 'tile-flag', title: item.status === 'failed' ? 'ingest failed' : 'not indexed yet' }, item.status === 'failed' ? 'failed' : 'not indexed')
      : null,
    h(
      'span',
      { class: 'tile-over' },
      h('span', { class: 'name' }, item.name),
      h(
        'span',
        { class: 'meta' },
        item.score != null ? h('span', {}, `★ ${item.score.toFixed(2)}`) : null,
        h('span', {}, kindLabel(item)),
        item.size != null && !isLocal(item) ? h('span', {}, fmtBytes(item.size)) : null,
      ),
    ),
  )
  img.addEventListener('load', () => img.classList.add('loaded'))
  img.addEventListener('error', () => el.classList.add('broken'))
  lazyThumb(img, item, index)

  // hover preview: play the clip muted, like the explore page does (only if it's on disk)
  if (item.kind !== 'image' && item.playable && isLocal(item)) {
    let timer, video
    el.addEventListener('pointerenter', (e) => {
      if (e.pointerType === 'touch') return
      timer = setTimeout(() => {
        video = h('video', { muted: true, playsinline: true, preload: 'auto' })
        video.muted = true
        video.src = `${item.media_url}#t=${item.start}`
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
        stopVideo(video)
        video.remove()
        video = null
      }
    })
  }
  return el
}

function renderFolders() {
  const { path, parent, folders } = state.mega
  const cards = folders.map((f) =>
    h(
      'button',
      { class: 'folder-card', type: 'button', onclick: () => openMega(f.path), title: f.path },
      icon('folder', 'icon lg'),
      h('span', {}, f.name),
    ),
  )
  if (parent != null) {
    cards.unshift(
      h('button', { class: 'folder-card up', type: 'button', onclick: () => openMega(parent), title: parent }, icon('up', 'icon lg'), h('span', {}, 'up a folder')),
    )
  }
  fill($('#folders'), ...cards)
  $('#folders').hidden = !cards.length || path == null
}

// ---- status line (loading / empty / errors) -------------------------------------

function setStatus(...nodes) {
  fill($('#status'), ...nodes)
}

function renderStatus() {
  if (state.loading) return setStatus(spinner())
  if (state.error) {
    return setStatus(
      h('span', { class: 'hand' }, 'something broke'),
      h('span', {}, state.error),
      state.mode === 'mega' && /log|sign/i.test(state.error)
        ? h('span', { class: 'block-line' }, 'sign in once on the server with ', h('code', {}, 'mega-login'), '.')
        : null,
    )
  }
  if (state.mode === 'mega') {
    const other = state.mega.other
    const note = other ? (other === 1 ? "1 other file here isn't a photo or video." : `${other} other files here aren't photos or videos.`) : ''
    if (state.items.length) return setStatus(note)
    return setStatus(
      state.mega.folders.length ? '' : h('span', { class: 'hand' }, 'empty folder'),
      h('span', {}, note || (state.mega.folders.length ? 'no photos or videos directly in this folder.' : '')),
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
      h('button', { class: 'sketch-btn', type: 'button', onclick: () => openMega('/') }, icon('folder', 'icon sm'), 'browse mega'),
      ' ',
      h('button', { class: 'sketch-btn', type: 'button', onclick: () => openImport() }, icon('import', 'icon sm'), 'import from mega'),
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

// ---- views: home feed, search results, mega folders ----------------------------

function setActiveNav(name) {
  $$('[data-nav]').forEach((b) => b.classList.toggle('active', b.dataset.nav === name))
}

function navFor(mode) {
  return mode === 'home' ? 'home' : mode === 'mega' ? 'mega' : 'search'
}

function clearButton() {
  return h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Back to the feed', title: 'back to the feed', onclick: () => goHome() }, icon('x'))
}

function renderHead() {
  const head = $('#results-head')
  head.className = 'results-head hand-rule-b'
  if (state.mode === 'home') {
    head.hidden = true
    return
  }
  head.hidden = false

  if (state.mode === 'mega') {
    const path = state.mega.path
    const parts = path.split('/').filter(Boolean)
    const crumbs = [h('button', { type: 'button', class: 'crumb', onclick: () => openMega('/') }, 'mega')]
    parts.forEach((p, i) => {
      const to = '/' + parts.slice(0, i + 1).join('/')
      crumbs.push(h('span', { class: 'sep' }, '/'))
      crumbs.push(
        i === parts.length - 1
          ? h('span', { class: 'crumb current' }, p)
          : h('button', { type: 'button', class: 'crumb', onclick: () => openMega(to) }, p),
      )
    })
    const n = state.items.length
    fill(head, 
      h(
        'div',
        { class: 'titles' },
        h('h1', { class: 'crumbs' }, crumbs),
        h(
          'p',
          { class: 'muted' },
          state.loading
            ? 'listing…'
            : `${state.mega.folders.length} folder${state.mega.folders.length === 1 ? '' : 's'} · ${n} photo${n === 1 ? '' : 's'} & video${n === 1 ? '' : 's'}`,
        ),
      ),
      h(
        'div',
        { class: 'head-actions' },
        h('button', { class: 'sketch-btn small', type: 'button', onclick: () => openFolderMeta(path) }, icon('tag', 'icon sm'), 'tags & caption'),
        h('button', { class: 'sketch-btn small', type: 'button', onclick: () => openImport(path) }, icon('import', 'icon sm'), 'import this folder'),
      ),
    )
    return
  }

  const s = getSettings()
  let title
  if (state.mode === 'image') title = 'results for your image'
  else if (state.mode === 'tag') title = state.query
  else title = `“${state.query}”`
  const sub = state.loading
    ? 'searching…'
    : state.mode === 'tag'
      ? `${state.items.length} file${state.items.length === 1 ? '' : 's'} tagged`
      : `${state.items.length} shown from ${state.hits} hit${state.hits === 1 ? '' : 's'} · k ${s.k} · ≥ ${Number(s.threshold).toFixed(2)} · ${s.max_per_video} per video`
  fill(head, 
    state.mode === 'image' && state.imageURL ? h('img', { class: 'query-img', src: state.imageURL, alt: 'query image' }) : null,
    h('div', { class: 'titles' }, h('h1', {}, title), h('p', { class: 'muted' }, sub)),
    clearButton(),
  )
}

/** Load the next page of the home feed; resolves to whether any items were added. */
async function loadFeed() {
  const home = state.home
  if (home.next == null || state.loading) return false
  const token = state.token
  const before = home.items.length
  state.loading = true
  renderStatus()
  try {
    const page = await api(`/api/feed?seed=${home.seed}&offset=${home.next}&limit=${PAGE}`)
    if (token !== state.token) return false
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
  return home.items.length > before
}

// folders already opened, so going back to one shows it at once: path -> {res, text, rendered, scroll}
const megaCache = new Map()
const MEGA_CACHE_MAX = 50

function beginView(mode) {
  const leaving = state.mode === 'mega' && megaCache.get(state.mega.path)
  if (leaving) Object.assign(leaving, { rendered: state.rendered, scroll: window.scrollY })
  state.token++
  closeDrawer()
  state.mode = mode
  state.error = null
  resetGrid()
  grid.classList.remove('instant')
  setActiveNav(navFor(mode))
  window.scrollTo({ top: 0 })
  return state.token
}

function goHome({ reshuffle = false, push = true } = {}) {
  beginView('home')
  if (reshuffle || state.home.total === null) {
    state.home = { seed: Math.floor(Math.random() * 2 ** 31), items: [], next: 0, total: null }
  }
  state.query = ''
  state.items = state.home.items // shared, so feed pages land in both
  state.loading = false
  renderHead()
  if (push && location.search) history.pushState({}, '', '/')
  renderMore(state.items.length)
  if (!state.items.length) loadFeed()
  else renderStatus()
}

async function runSearch(kind, value, { push = true } = {}) {
  const token = beginView(kind)
  state.items = []
  state.hits = 0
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
  renderHead()
  renderStatus()
  if (push) history.pushState({}, '', kind === 'image' ? '/?image' : `/?q=${encodeURIComponent(value)}`)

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

async function openMega(path = '/', { push = true } = {}) {
  const token = beginView('mega')
  const show = (res, count) => {
    state.mega = { path: res.path, parent: res.parent, folders: res.folders, other: res.other_files }
    state.items = res.items
    state.loading = false
    renderHead()
    renderFolders()
    renderMore(count)
    renderStatus()
  }

  const cached = megaCache.get(path)
  if (push) history.pushState({}, '', `/?mega=${encodeURIComponent(path)}`)
  if (cached) {
    grid.classList.add('instant')
    show(cached.res, push ? PAGE : Math.max(PAGE, cached.rendered))
    if (!push) window.scrollTo({ top: cached.scroll }) // back or forward: where you left off
  } else {
    state.items = []
    state.loading = true
    state.mega = { path, parent: null, folders: [], other: 0 }
    renderHead()
    renderStatus()
  }

  // a cached folder is listed again too, in case it changed
  try {
    const res = await api(`/api/mega/ls?path=${encodeURIComponent(path)}`)
    const text = JSON.stringify(res)
    if (cached?.text === text) return
    const current = token === state.token
    // the viewer and swipe view go by position, so don't change the list under them
    if (cached && current && document.querySelector('dialog[open]')) return
    megaCache.delete(res.path) // so the newest is last
    megaCache.set(res.path, { res, text, rendered: 0, scroll: 0 })
    if (megaCache.size > MEGA_CACHE_MAX) megaCache.delete(megaCache.keys().next().value)
    if (!current) return
    const { rendered } = state
    const top = window.scrollY
    resetGrid()
    show(res, Math.max(PAGE, rendered))
    if (cached) window.scrollTo({ top })
  } catch (e) {
    if (token !== state.token) return
    if (cached) {
      toast(`couldn't refresh this folder: ${e.message}`)
      return
    }
    state.error = e.message
    state.loading = false
    renderHead()
    renderFolders()
    renderStatus()
  }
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
setThumbList(() => state.items)

const endObserver = new IntersectionObserver(
  (entries) => {
    if (!entries.at(-1).isIntersecting) return
    if (state.rendered < state.items.length) {
      renderMore()
      renderStatus()
    } else if (state.mode === 'home') {
      loadFeed()
    }
  },
  { rootMargin: '2500px 0px' }, // well ahead, so there is time to get the thumbnails
)

/** Check whether the end of the list is still near. The observer only reports changes, so without
 * this it would stay silent if the tiles just added weren't enough to push the end away. */
function watchEnd() {
  endObserver.unobserve($('#sentinel'))
  endObserver.observe($('#sentinel'))
}
watchEnd()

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
  setActiveNav(navFor(state.mode))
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
    fill(ul, h('li', { class: 'empty' }, 'no recent searches.'))
    return
  }
  fill(ul, 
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

// ---- swipe view -------------------------------------------------------------------

function openSwipeAt(index) {
  openSwipe(index, {
    items: () => state.items,
    more: state.mode === 'home' ? loadFeed : null,
    onInfo: (i) => {
      pauseSwipe(true)
      openViewer(i)
    },
    onTag: (t) => {
      $('#swipe').close()
      searchText(`#${t}`)
    },
    onClose: (i) => {
      if (i >= state.rendered) renderMore(i - state.rendered + PAGE)
      $$('.tile', grid)[i]?.scrollIntoView({ block: 'center' })
    },
  })
}
$('#swipe-fab').addEventListener('click', () => {
  // start from the first tile on screen, so it continues where you are
  const tiles = $$('.tile', grid)
  const first = tiles.findIndex((t) => t.getBoundingClientRect().bottom > 80)
  openSwipeAt(Math.max(0, first))
})

// ---- viewer -------------------------------------------------------------------------

const viewer = $('#viewer')
let viewerIndex = -1
let viewerToken = 0

function openViewer(index) {
  viewerIndex = index
  renderViewer()
  if (!viewer.open) viewer.showModal()
}

function stopViewerMedia() {
  stopVideo($('video', viewer))
}

function showViewerMedia(item, box, onDownload) {
  if (item.kind === 'image') {
    const img = h('img', { src: item.media_url, alt: item.name })
    img.addEventListener('error', () => {
      if (!item.remote || !onDownload || !img.isConnected) return
      item.local = false // the server only keeps the last few hundred; get it again
      onDownload()
    })
    fill(box, img)
    return () => {}
  }
  const video = h('video', { controls: true, playsinline: true, autoplay: true, poster: item.thumb_url })
  // scrubbing out of the clip stops looping it, instead of jumping back
  const setLoop = loopClip(video, item, () => $('#viewer-loop')?.click())
  video.addEventListener('error', () => {
    if (!isLocal(item)) {
      // MEGAcmd couldn't stream it, or the browser can't play it; don't fetch a big file unasked
      fill(box,
        h('img', { src: item.thumb_url, alt: item.name }),
        h(
          'div',
          { class: 'unplayable' },
          "couldn't stream this video. ",
          h('button', { class: 'sketch-btn small', type: 'button', onclick: onDownload }, 'download it instead'),
        ),
      )
      return
    }
    fill(box, 
      h('img', { src: item.thumb_url, alt: item.name }),
      h(
        'div',
        { class: 'unplayable' },
        `your browser can't play this ${item.name.split('.').pop()} file. `,
        h('a', { href: item.media_url, target: '_blank', rel: 'noopener' }, 'download the original'),
      ),
    )
  })
  video.src = item.media_url
  fill(box, video)
  video.play().catch(() => {
    // autoplay with sound can be blocked; muted is always allowed
    video.muted = true
    video.play().catch(() => {})
  })
  return setLoop
}

function renderViewer() {
  stopViewerMedia()
  const token = ++viewerToken
  const item = state.items[viewerIndex]
  if (!item) return
  const box = $('#viewer-media')
  let setLoop = () => {}
  let looping = true
  const onLoop = (on) => {
    looping = on
    setLoop(on)
  }

  const download = () => {
    const note = h('div', { class: 'unplayable' }, 'waiting to download from mega…')
    const poster = h('img', { src: item.thumb_url, alt: item.name })
    poster.addEventListener('error', () => poster.remove())
    fill(box, poster, note)
    ensureLocal(item, (st) => {
      if (token === viewerToken) note.textContent = progressText(st)
    })
      .then((ok) => {
        if (ok && token === viewerToken && viewer.open) {
          setLoop = showViewerMedia(item, box)
          looping = true
          renderViewerInfo(item, onLoop) // now with the loop and open-original buttons
        }
      })
      .catch((e) => {
        if (token === viewerToken) note.textContent = e.message
      })
  }
  if (canOpen(item)) setLoop = showViewerMedia(item, box, download)
  else download()
  renderViewerInfo(item, onLoop)
  $('#viewer-prev').disabled = viewerIndex <= 0
  $('#viewer-next').disabled = viewerIndex >= state.items.length - 1 && !(state.mode === 'home' && state.home.next != null)
}

function renderViewerInfo(item, setLoop) {
  let looping = true
  const facts = [
    h('span', { class: 'pill' }, item.kind === 'clip' ? 'clip' : item.kind === 'video' ? 'full video' : 'photo'),
    item.kind === 'clip' ? h('span', { class: 'pill' }, `${fmtTime(item.start)} – ${fmtTime(item.end)}`) : null,
    item.kind === 'video' && item.end ? h('span', { class: 'pill' }, fmtTime(item.end)) : null,
    item.score != null ? h('span', { class: 'pill' }, `match ${item.score.toFixed(3)}`) : null,
    item.remote && item.status !== 'done'
      ? h('span', { class: 'pill' }, item.status === 'failed' ? 'ingest failed' : 'not indexed')
      : null,
    item.size != null ? h('span', { class: 'pill' }, fmtBytes(item.size)) : null,
  ]

  const loopBtn =
    item.kind === 'clip' && canOpen(item)
      ? h(
          'button',
          {
            class: 'sketch-btn',
            id: 'viewer-loop',
            type: 'button',
            onclick: (e) => {
              looping = !looping
              e.currentTarget.textContent = looping ? 'play past the clip' : 'loop the clip'
              setLoop(looping)
            },
          },
          'play past the clip',
        )
      : null

  // MEGA paths start with "/"; local files (ingest.py --file) have a drive or home path
  const browsable = item.remote && item.folder.startsWith('/')
  const folderEl = browsable
    ? h('button', { type: 'button', class: 'folder link-btn', onclick: () => { closeOverlays(); openMega(item.folder) } }, item.folder)
    : h('p', { class: 'folder' }, item.folder)

  fill($('#viewer-info'), 
    h('section', { class: 'title hand-rule-b' }, h('h2', {}, item.name), folderEl),
    h('section', {}, h('div', { class: 'facts' }, facts)),
    item.transcript
      ? h('section', {}, h('h3', {}, item.kind === 'clip' ? 'said in this clip' : 'transcript'), h('p', { class: 'transcript' }, item.transcript))
      : null,
    h(
      'section',
      {},
      metaEditor(
        { handle: item.handle, path: item.path },
        {
          onTags: (tags) => {
            // every item of this file shows the same tags
            for (const it of state.items) if (it.handle === item.handle) it.tags = tags
          },
          onFolder: (folder) => {
            closeOverlays()
            if (folder.startsWith('/')) openMega(folder)
          },
        },
      ),
    ),
    h(
      'section',
      { class: 'viewer-actions' },
      loopBtn,
      swipeOpen()
        ? null
        : h('button', { class: 'sketch-btn', type: 'button', onclick: () => { const i = viewerIndex; viewer.close(); openSwipeAt(i) } }, 'swipe from here'),
      canOpen(item) ? h('a', { class: 'sketch-btn', href: item.media_url, target: '_blank', rel: 'noopener' }, 'open original') : null,
      h('button', { class: 'sketch-btn', type: 'button', onclick: () => copyText(item.path) }, 'copy path'),
    ),
  )
}

function closeOverlays() {
  if (viewer.open) viewer.close()
  if (swipeOpen()) $('#swipe').close()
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
  renderViewer()
}

holdToFastForward($('#viewer-media'), 96) // not on the browser's own controls
$('#viewer-prev').addEventListener('click', () => stepViewer(-1))
$('#viewer-next').addEventListener('click', () => stepViewer(1))
viewer.addEventListener('click', (e) => {
  if (e.target === viewer || e.target.closest('[data-close]')) viewer.close()
})
viewer.addEventListener('close', () => {
  viewerToken++
  stopViewerMedia()
  fill($('#viewer-media'))
  if (swipeOpen()) {
    pauseSwipe(false)
    return
  }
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
  if (e.target.closest('input, textarea, video')) return
  if (e.key === 'ArrowLeft') stepViewer(-1)
  if (e.key === 'ArrowRight') stepViewer(1)
})

// ---- folder tags & caption dialog -------------------------------------------------

const folderDlg = $('#folder-meta')
function openFolderMeta(folder) {
  $('#folder-meta-path').textContent = folder
  fill($('#folder-meta-body'), 
    metaEditor(
      { folder },
      {
        onTags: () => {
          // folder tags reach every file below; reload so the tiles show them
          state.home.total = null
        },
        onFolder: (f) => {
          folderDlg.close()
          openMega(f)
        },
      },
    ),
  )
  folderDlg.showModal()
}
folderDlg.addEventListener('click', (e) => {
  if (e.target === folderDlg || e.target.closest('[data-close]')) folderDlg.close()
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
    const clamped = Math.min(parseFloat(num.max), Math.max(parseFloat(num.min), v))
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
    // show the new clips if the feed was empty; otherwise leave the user's view alone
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
  } catch {
    pollTimer = setTimeout(pollImport, 5000)
  }
}

function openImport(folderPath) {
  const folder = $('#import-folder')
  if (folderPath && importState !== 'running' && importState !== 'indexing') folder.value = folderPath
  else if (!folder.value) folder.value = localStorage.getItem(FOLDER_KEY) || megaFolder || ''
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
    const st = await api('/api/import', { json: { folder, limit } })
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
    else if (nav === 'mega') openMega(state.mode === 'mega' ? '/' : localStorage.getItem('vsearch.megaPath') || '/')
    else if (nav === 'import') openImport()
    else if (nav === 'settings') openSettings()
  })
}
$$('.nav-item[data-nav="home"]').forEach((b) => (b.title = 'click again to reshuffle'))

// remember where the explorer was, so the nav button returns there
new MutationObserver(() => {
  if (state.mode === 'mega') localStorage.setItem('vsearch.megaPath', state.mega.path)
}).observe($('#results-head'), { childList: true })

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
  closeOverlays()
  const params = new URLSearchParams(location.search)
  const q = params.get('q')
  if (q) runSearch('text', q, { push })
  else if (params.has('mega')) openMega(params.get('mega') || '/', { push })
  else if (params.has('image') && state.imageBlob) runSearch('image', state.imageBlob, { push })
  else goHome({ push })
}
history.scrollRestoration = 'manual' // openMega does it; the browser would jump to the top after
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
