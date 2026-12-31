const container = document.querySelector('#panels')
const models = ['Claude', 'GPT', 'Gemini']

function element(tag, className, text = '') {
  const node = document.createElement(tag)
  node.className = className
  node.textContent = text
  return node
}

// Only application-owned geometry is inserted as SVG.
function symbol(index, decorative) {
  const paths = [
    '<path d="M50 7V93M7 50H93M20 20L80 80M20 80L80 20"/>',
    '<path d="M50 6 88 28V72L50 94 12 72V28ZM50 29 68 40V60L50 71 32 60V40Z"/>',
    '<path d="M50 6Q54 46 94 50Q54 54 50 94Q46 54 6 50Q46 46 50 6Z" fill="currentColor"/>',
  ]
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
  svg.setAttribute('viewBox', '0 0 100 100')
  svg.setAttribute('aria-hidden', 'true')
  if (decorative) {
    const shape = ['<ellipse cx="50" cy="50" rx="15" ry="46"/>',
      '<rect x="14" y="14" width="72" height="72" rx="20"/>',
      '<path d="M50 3Q55 45 97 50Q55 55 50 97Q45 55 3 50Q45 45 50 3Z"/>'][index]
    for (let i = 0; i < 18; i++) {
      svg.insertAdjacentHTML('beforeend', `<g transform="rotate(${i * [10, 5, 5][index]} 50 50)">${shape}</g>`)
    }
  } else {
    svg.classList.add('mark')
    svg.style.strokeWidth = 10
    svg.innerHTML = paths[index]
  }
  return svg
}

const panels = models.map((name, index) => {
  const panel = document.createElement('article')
  panel.id = name.toLowerCase()
  panel.setAttribute('aria-label', name)
  const header = document.createElement('header')
  header.append(symbol(index, false), name)
  if (name === 'Gemini') header.append(element('small', '', 'Web search'))
  const status = element('span', 'sr')
  status.setAttribute('role', 'status')
  const history = element('div', 'history')
  history.tabIndex = 0
  history.setAttribute('aria-label', name + ' conversation')
  const idle = element('div', 'idle')
  const caption = element('span', '')
  idle.append(symbol(index, true), caption)
  panel.append(header, status, history, idle)
  container.append(panel)
  return { name, key: panel.id, history, status, idle, caption }
})

export function sources(node, text) {
  let start = 0
  for (const match of text.matchAll(/\bhttps?:\/\/[^\s<>"'\\]+/giu)) {
    let raw = match[0].replace(/[.,!?;:\]}]+$/, '')
    if (raw.endsWith(')')) {
      let balance = 0
      for (const char of raw) {
        if (char === '(') balance++
        if (char === ')') balance--
      }
      while (balance < 0 && raw.endsWith(')')) {
        raw = raw.slice(0, -1)
        balance++
      }
    }
    let url
    try { url = new URL(raw) } catch { continue }
    if (!/^https?:\/\/[^/]/i.test(raw) || !url.hostname || url.username || url.password) continue
    const link = element('a', '', raw)
    link.href = url.href
    link.target = '_blank'
    link.rel = 'noopener noreferrer'
    node.append(text.slice(start, match.index), link)
    start = match.index + raw.length
  }
  node.append(text.slice(start))
}

function answer(key, result) {
  const node = element('div', result.status)
  if (result.status === 'pending') node.append('Waiting for response…')
  if (result.status === 'failed') {
    node.append(result.message)
    if (result.reset_at) node.append('\nResets ' + new Date(result.reset_at).toLocaleString())
  }
  if (result.status === 'answered') {
    if (key === 'gemini') sources(node, result.text)
    else node.append(result.text)
  }
  return node
}

let displayed
export function renderPanels(chat) {
  const changed = displayed !== chat
  displayed = chat
  const turns = chat.turns || []
  if (changed) container.scrollTop = 0
  for (const { name, key, history, status, idle, caption } of panels) {
    if (changed) history.replaceChildren()
    idle.hidden = turns.length > 0
    caption.textContent = chat.id ? (chat.readError || 'Loading…') : 'Ready for your prompt'
    const state = turns.at(-1)?.results[key].status || caption.textContent
    const announcement = name + ' · ' + state
    if (status.textContent !== announcement) status.textContent = announcement

    // Final results never change. Keep their DOM and scroll position while polling.
    const count = history.childElementCount / 2
    if (count && history.lastChild.classList.contains('pending')) {
      const result = turns[count - 1].results[key]
      if (result.status !== 'pending') history.lastChild.replaceWith(answer(key, result))
    }
    for (const turn of turns.slice(count)) {
      const prompt = element('div', 'prompt')
      prompt.append(element('span', 'you', 'You'), turn.prompt)
      history.append(prompt, answer(key, turn.results[key]))
    }
    if (turns.length > count) showLatest(history)
  }
}

function showLatest(history) {
  if (history.firstChild) {
    history.scrollTop = history.lastChild.previousSibling.offsetTop - history.firstChild.offsetTop
  }
}

matchMedia('(max-width: 740px)').addEventListener('change', () => {
  for (const { history } of panels) showLatest(history)
})
