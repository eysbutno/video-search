// Load tile thumbnails as they come into view, the ones on screen first.
//
// The browser's own loading="lazy" starts thousands of pixels ahead and then works through
// everything it started, in order. MEGA previews take most of a second each, so after a
// scroll the tiles on screen would wait behind all the ones already passed.

const MAX_LOADING = 4 // as many as the server fetches at once; also leaves connections for opening files

const urls = new WeakMap() // img -> its thumbnail's URL
const wanted = new Set() // in or near view, and not started yet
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

/** Set img.src to url once it is in view and it's its turn. */
export function lazyThumb(img, url) {
  urls.set(img, url)
  observer.observe(img)
}

/** The waiting image nearest to the middle of the screen. */
function nearest() {
  let best = null
  let least = Infinity
  for (const img of wanted) {
    const box = img.getBoundingClientRect()
    const distance = Math.abs((box.top + box.bottom - innerHeight) / 2)
    if (distance < least) [best, least] = [img, distance]
  }
  return best
}

function pump() {
  while (loading < MAX_LOADING && wanted.size) {
    const img = nearest()
    wanted.delete(img)
    observer.unobserve(img)
    loading++
    const done = () => {
      img.removeEventListener('load', done)
      img.removeEventListener('error', done)
      loading--
      pump()
    }
    img.addEventListener('load', done)
    img.addEventListener('error', done)
    img.src = urls.get(img)
  }
}
