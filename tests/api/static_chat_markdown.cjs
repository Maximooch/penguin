// Exercise the shipped renderer without browser plugins, a network, or a provider.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

const dir = path.resolve(__dirname, '../../penguin/web/static')
const source = fs.readFileSync(path.join(dir, 'chat-markdown.js'), 'utf8')
const page = fs.readFileSync(path.join(dir, 'index.html'), 'utf8')
assert.ok(!page.includes('v-html'))
assert.ok(page.includes('/static/chat-markdown.js'))
assert.ok(page.includes('<chat-markdown'))
const context = {
    URL, window: {},
    Vue: { h: (tag, props, children) => ({ tag, props, children }) },
    marked: {},
}
vm.runInNewContext(source, context)
function render(tokens, content = 'Fallback <b>literal</b>') {
    context.marked.lexer = () => tokens
    return context.window.PenguinChatMarkdown.render.call({ content }).children
}

const text = value => ({ type: 'text', text: value })
const link = href => ({ type: 'link', href, tokens: [text('label')], target: '_self', title: 'extra' })
const unsafe = [
    'file:///private.txt', 'data:text/plain,invalid', '/local-endpoint', '#fragment', '//host.example',
    'https://user:secret@host.example/', 'https://host.example/\nmore', 'https:\\host.example',
]
const items = render([
    { type: 'paragraph', tokens: [{ type: 'strong', tokens: [text('bold')] }] },
    { type: 'html', raw: '<b>literal</b>' },
    { type: 'image', href: 'https://private.invalid/image', text: 'alt' },
    { type: 'code', text: '<p>code</p>', lang: 'untrusted' },
    { type: 'heading', depth: 'script', tokens: [text('title')] },
    { type: 'list', ordered: true, start: 3, items: [{ type: 'list_item', tokens: [text('item')] }] },
    { type: 'table', header: [{ tokens: [text('Name')] }], rows: [[{ tokens: [text('A')] }]] },
    link('https://docs.example/guide'),
    ...unsafe.map(link),
])
assert.equal(items[0].children[0].tag, 'strong')
assert.equal(items[0].children[0].children[0], 'bold')
assert.equal(items[1], '<b>literal</b>')
assert.equal(items[2], 'alt')
assert.equal(items[3].children[0].children, '<p>code</p>')
assert.equal(items[4].tag, 'h2')
assert.equal(items[5].tag, 'ol')
assert.equal(items[5].props.start, 3)
assert.equal(items[5].children[0].tag, 'li')
assert.equal(items[6].children[0].children[0].children[0].tag, 'th')
assert.equal(items[7].tag, 'a')
assert.equal(items[7].props.href, 'https://docs.example/guide')
assert.equal(items[7].props.rel, 'noopener noreferrer')
assert.equal(items[7].props.target, '_blank')
assert.equal(items[7].props.title, undefined)
assert.equal(items.slice(8).length, unsafe.length)
assert.ok(items.slice(8).every(item => item === 'label'))
assert.equal(render(null)[0], 'Fallback <b>literal</b>')
const cyclic = { type: 'strong', tokens: [] }
cyclic.tokens.push(cyclic)
assert.equal(render([cyclic])[0], 'Fallback <b>literal</b>')
assert.equal(render(Array(12001).fill(text('part')))[0], 'Fallback <b>literal</b>')
const large = 'a'.repeat(128 * 1024 + 1)
assert.equal(render([text('ignored')], large)[0], large)
