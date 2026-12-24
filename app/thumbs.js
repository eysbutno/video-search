// Load tile thumbnails as they come into view, the ones on screen first.
//
// The browser's own loading="lazy" starts thousands of pixels ahead and then works through
// everything it started, in order. So after a scroll the tiles on screen would wait behind
// all the ones already passed.
//
// MEGA's previews take a good part of a second each, but many can be fetched at once. The
// browser only makes six requests at a time, so the server is told in one go which ones will
// be needed (warmPreviews), and has most of them ready by the time an image asks. When it has
// nothing more urgent to do, it goes on with the rest of the list.

import { isLocal } from './util.js'

const MAX_LOADING = 4 // leaves connections for opening files
const AHEAD = 2500 // px around the screen to have the server fetch previews for
const MAX_WARM = 100 // previews to ask for at once
const MAX_LATER = 500 // how many more to get after those; about 40 MB
const LATER_STEP = 250 // ask for others once this many tiles away from where that started

const items = new WeakMap() // img -> its item
const places = new WeakMap() // img -> its index in the list
let currentList = () => []
let later = { list: null, from: 0 } // what the server was last given to go on with
const wanted = new Set() // in or near view, and not started yet
const ahead = new Set() // within AHEAD, and not loaded yet
let loading = 0

const observer = new IntersectionObserver(
  (entries) => {
    for (const e of entries) {
      if (e.isIntersecting) wanted.add(e.target)
      else wanted.delete(e.target) // scrolled past, or its view was closed
    }
    pump()
  },
  { rootMargin: '300px 0px' },
)

let warmTimer
const aheadObserver = new IntersectionObserver(
  (entries) => {
    let more = false
    for (const e of entries) {
      if (e.isIntersecting) {
        ahead.add(e.target)
        more = true
      } else ahead.delete(e.target)
    }
    if (!more) return
    clearTimeout(warmTimer)
    warmTimer = setTimeout(warmAhead, 40)
  },
  { rootMargin: `${AHEAD}px 0px` },
)

/** Say where to find the list that the tiles are showing: get() returns its items. */
export function setThumbList(get) {
  currentList = get
}

/** Show the thumbnail of item, which is at index in the list, in img once it's in view and its turn. */
export function lazyThumb(img, item, index) {
  items.set(img, item)
  places.set(img, index)
  observer.observe(img)
  if (fromMega(item)) aheadObserver.observe(img)
}

const fromMega = (item) => item.remote && !isLocal(item)

function warmAhead() {
  const near = byDistance(ahead)
  if (!near.length) return
  const list = currentList()
  const at = places.get(near[0])
  let rest = null
  if (list !== later.list || Math.abs(at - later.from) >= LATER_STEP) {
    later = { list, from: at }
    // onwards from here, and then back towards the start
    rest = [...list.slice(at), ...list.slice(0, at).reverse()]
  }
  warmPreviews(near.map((img) => items.get(img)), rest)
}

/**
 * Have the server fetch these items' previews from MEGA, in this order, instead of any it was
 * asked for before. With rest, it goes on with those when it has time.
 */
export function warmPreviews(list, rest = null) {
  const pick = (from, max) =>
    from
      .filter(fromMega)
      .slice(0, max)
      .map(({ handle, path }) => ({ handle, path }))
  const files = pick(list, MAX_WARM)
  if (!files.length) return
  fetch('/api/mega/previews', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ files, later: rest && pick(rest, MAX_LATER) }),
  }).catch(() => {}) // the images still load without it
}

/** The images, nearest to the middle of the screen first. */
function byDistance(imgs) {
  const distance = (img) => {
    const box = img.getBoundingClientRect()
    return Math.abs((box.top + box.bottom - innerHeight) / 2)
  }
  return [...imgs]
    .map((img) => [distance(img), img])
    .sort((a, b) => a[0] - b[0])
    .map(([, img]) => img)
}

function pump() {
  if (loading >= MAX_LOADING || !wanted.size) return
  for (const img of byDistance(wanted).slice(0, MAX_LOADING - loading)) {
    wanted.delete(img)
    observer.unobserve(img)
    loading++
    const done = () => {
      img.removeEventListener('load', done)
      img.removeEventListener('error', done)
      aheadObserver.unobserve(img)
      ahead.delete(img)
      loading--
      pump()
    }
    img.addEventListener('load', done)
    img.addEventListener('error', done)
    img.src = items.get(img).thumb_url
  }
}
