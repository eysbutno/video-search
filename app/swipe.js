// Reels-style swipe view: one item per screen, snapping vertically, over whatever collection
// is showing (the feed, search results or a MEGA folder).

import { $, canOpen, ensureLocal, fill, fmtTime, h, icon, isLocal, loopClip, progressText, stopVideo } from './util.js'

const dlg = $('#swipe')
const track = $('#swipe-track')
const counter = $('#swipe-count')
const muteBtn = $('#swipe-mute')

let ctx = null // {items: () => [], more: async () => bool, onInfo(index), onClose(index), onTag(tag)}
let active = -1
let muted = localStorage.getItem('vsearch.swipeMuted') === '1'
const mounted = new Map() // index -> {video, setLoop}
let observer = null

const KEEP = 2 // slides either side of the current one that keep their media

/**
 * Open at items[index]. hooks.items() returns the live list, so items added by more()
 * appear as you scroll.
 */
export function openSwipe(index, hooks) {
  ctx = hooks
  fill(track)
  mounted.clear()
  active = -1
  observer?.disconnect()
  observer = new IntersectionObserver(onIntersect, { root: track, threshold: 0.6 })
  appendSlides()
  renderMute()
  dlg.showModal()
  const slide = track.children[index]
  if (slide) {
    track.scrollTop = slide.offsetTop
    activate(index)
  }
}

export const swipeOpen = () => dlg.open

/** Pause while another dialog (the viewer) covers it, and resume after. */
export function pauseSwipe(paused) {
  const m = mounted.get(active)
  if (!m?.video) return
  if (paused) m.video.pause()
  else m.video.play().catch(() => {})
}

function appendSlides() {
  const items = ctx.items()
  for (let i = track.children.length; i < items.length; i++) {
    const slide = h('section', { class: 'slide', 'data-i': i, 'aria-roledescription': 'slide' })
    track.append(slide)
    observer.observe(slide)
  }
}

function onIntersect(entries) {
  for (const e of entries) {
    if (e.isIntersecting) activate(Number(e.target.dataset.i))
  }
}

async function activate(index) {
  if (index === active) return
  const prev = mounted.get(active)
  prev?.video?.pause()
  active = index
  const items = ctx.items()
  counter.textContent = `${index + 1} / ${items.length}`

  for (let i = 0; i < track.children.length; i++) {
    const near = Math.abs(i - index) <= KEEP
    if (near && !mounted.has(i)) mount(i)
    if (!near && mounted.has(i)) unmount(i)
  }
  const cur = mounted.get(index)
  if (cur?.video) playActive(cur.video)

  // fetch the next page before running out
  if (index >= items.length - 3 && ctx.more) {
    if (await ctx.more()) appendSlides()
  }
}

function playActive(video) {
  video.muted = muted
  video.play().catch(() => {
    // autoplay with sound can be refused; muted always works
    video.muted = true
    video.play().catch(() => {})
  })
}

function mount(i) {
  const item = ctx.items()[i]
  const slide = track.children[i]
  const entry = { video: null }
  mounted.set(i, entry)

  const box = h('div', { class: 'slide-media' })
  const poster = h('img', { class: 'slide-poster', src: item.thumb_url, alt: '' })
  poster.addEventListener('error', () => poster.remove())
  box.append(poster)

  const note = h('div', { class: 'slide-note', hidden: true })
  const bar = h('div', { class: 'slide-progress' }, h('span'))
  const tapIcon = h('div', { class: 'slide-tap', hidden: true }, icon('play', 'icon lg'))

  const show = () => {
    if (mounted.get(i) !== entry) return // scrolled far away meanwhile
    if (item.kind === 'image') {
      const img = h('img', { class: 'slide-full', src: item.media_url, alt: item.name })
      img.addEventListener('load', () => poster.remove())
      box.append(img)
      return
    }
    if (!item.playable) {
      note.textContent = `your browser can't play this ${item.name.split('.').pop()} file`
      note.hidden = false
      return
    }
    const video = h('video', { class: 'slide-full', playsinline: true, preload: 'auto', loop: item.kind !== 'clip' })
    video.muted = muted
    entry.setLoop = loopClip(video, item)
    video.addEventListener('playing', () => poster.remove())
    video.addEventListener('timeupdate', () => {
      const len = item.kind === 'clip' ? item.end - item.start : video.duration
      const t = item.kind === 'clip' ? video.currentTime - item.start : video.currentTime
      if (len > 0) bar.firstChild.style.width = `${Math.min(100, (100 * t) / len)}%`
    })
    video.addEventListener('error', () => {
      if (mounted.get(i) !== entry) return
      note.hidden = false
      if (isLocal(item)) {
        note.textContent = "couldn't play this video"
        return
      }
      const retry = () => {
        video.remove()
        entry.video = null
        download()
      }
      fill(note, "couldn't stream this video. ", h('button', { class: 'sketch-btn small', type: 'button', onclick: retry }, 'download it instead'))
    })
    video.src = item.media_url
    entry.video = video
    box.append(video)
    if (i === active) playActive(video)
  }

  const download = () => {
    note.hidden = false
    note.textContent = 'waiting to download from mega…'
    ensureLocal(item, (st) => (note.textContent = progressText(st)))
      .then((ok) => {
        if (ok) {
          note.hidden = true
          show()
        }
      })
      .catch((e) => (note.textContent = e.message))
  }

  if (isLocal(item)) show()
  else {
    // only stream or download the current slide and the next one, not everything nearby
    const start = canOpen(item) ? show : download
    if (Math.abs(i - active) <= 1) start()
    else entry.start = start
  }

  box.addEventListener('click', () => {
    const v = entry.video
    if (!v) return
    if (v.paused) {
      v.play().catch(() => {})
      tapIcon.hidden = true
    } else {
      v.pause()
      tapIcon.hidden = false
    }
  })

  const time =
    item.kind === 'clip'
      ? `${fmtTime(item.start)} – ${fmtTime(item.end)}`
      : item.kind === 'video'
        ? item.end
          ? `full video · ${fmtTime(item.end)}`
          : 'video'
        : 'photo'
  const cap = h(
    'div',
    { class: 'slide-cap' },
    h('strong', {}, item.name),
    h('span', { class: 'slide-folder' }, item.folder),
    h(
      'span',
      { class: 'slide-meta' },
      time,
      item.score != null ? ` · ★ ${item.score.toFixed(2)}` : '',
      item.remote && item.status !== 'done' ? ' · not indexed' : '',
    ),
    item.tags.length
      ? h(
          'span',
          { class: 'slide-tags' },
          item.tags.map((t) => h('button', { type: 'button', onclick: () => ctx.onTag?.(t) }, `#${t}`)),
        )
      : null,
    item.transcript && item.kind === 'clip' ? h('span', { class: 'slide-transcript' }, item.transcript) : null,
  )
  const actions = h(
    'div',
    { class: 'slide-actions' },
    h(
      'button',
      { type: 'button', class: 'icon-btn', 'aria-label': 'Details, tags and caption', onclick: () => ctx.onInfo(i) },
      icon('info'),
    ),
    h('a', { class: 'icon-btn', href: item.media_url, target: '_blank', rel: 'noopener', 'aria-label': 'Open original' }, icon('external')),
  )
  fill(slide, box, tapIcon, note, cap, actions, item.kind !== 'image' ? bar : '')
}

function unmount(i) {
  const entry = mounted.get(i)
  stopVideo(entry?.video)
  mounted.delete(i)
  track.children[i] && fill(track.children[i])
}

// the slide after the current one starts downloading too, once it's next in line
track.addEventListener('scroll', () => {
  for (const [i, entry] of mounted) {
    if (entry.start && Math.abs(i - active) <= 1) {
      const start = entry.start
      entry.start = null
      start()
    }
  }
})

function renderMute() {
  fill(muteBtn, icon(muted ? 'mute' : 'volume'))
  muteBtn.setAttribute('aria-label', muted ? 'Unmute' : 'Mute')
}
function toggleMute() {
  muted = !muted
  localStorage.setItem('vsearch.swipeMuted', muted ? '1' : '0')
  const v = mounted.get(active)?.video
  if (v) v.muted = muted
  renderMute()
}
muteBtn.addEventListener('click', toggleMute)

function go(delta) {
  const next = track.children[active + delta]
  if (next) next.scrollIntoView({ behavior: 'smooth' })
}

dlg.addEventListener('keydown', (e) => {
  if (document.querySelector('dialog[open]:not(#swipe)')) return // the viewer is on top
  if (e.target.closest('input, textarea')) return
  if (e.key === 'ArrowDown' || e.key === 'j' || e.key === 'PageDown') go(1)
  else if (e.key === 'ArrowUp' || e.key === 'k' || e.key === 'PageUp') go(-1)
  else if (e.key === 'm') toggleMute()
  else if (e.key === ' ') {
    const v = mounted.get(active)?.video
    if (v) v.paused ? v.play().catch(() => {}) : v.pause()
  } else return
  e.preventDefault()
})

$('#swipe-close').addEventListener('click', () => dlg.close())
dlg.addEventListener('close', () => {
  for (const i of [...mounted.keys()]) unmount(i)
  observer?.disconnect()
  fill(track)
  ctx?.onClose?.(active)
})
