// The chat API returns untrusted text. Parse structure, then create only fixed
// Vue elements. Raw HTML, image URLs and arbitrary token properties stay inert.
window.PenguinChatMarkdown = (() => {
    const { h } = Vue
    const maxLength = 128 * 1024
    const maxNodes = 12000
    const maxDepth = 32

    function safeDestination(href) {
        if (typeof href !== 'string' || /[\u0000-\u0020\u007f\\]/.test(href)) return null
        try {
            const link = new URL(href)
            if (!['https:', 'http:'].includes(link.protocol) || link.username || link.password) return null
            return link.href
        } catch {
            return null
        }
    }

    function children(source) {
        if (source.length > maxLength) return [source]
        let remaining = maxNodes
        function render(tokens, depth = 0) {
            if (depth > maxDepth || !Array.isArray(tokens)) throw new Error('Invalid Markdown tree')
            return tokens.flatMap(token => {
                if (--remaining < 0) throw new Error('Long Markdown tree')
                const text = typeof token.text === 'string' ? token.text : ''
                const nested = () => token.tokens?.length ? render(token.tokens, depth + 1) : [text]
                switch (token.type) {
                    case 'paragraph': return h('p', null, nested())
                    case 'heading': {
                        const level = Number.isInteger(token.depth) && token.depth >= 1 && token.depth <= 6
                            ? token.depth : 2
                        return h('h' + level, null, nested())
                    }
                    case 'blockquote': return h('blockquote', null, nested())
                    case 'strong': return h('strong', null, nested())
                    case 'em': return h('em', null, nested())
                    case 'del': return h('del', null, nested())
                    case 'codespan': return h('code', null, text)
                    case 'code': return h('pre', null, [h('code', null, text)])
                    case 'br': return h('br')
                    case 'hr': return h('hr')
                    case 'text': return nested()
                    case 'escape': return text
                    case 'space': return []
                    case 'checkbox': return token.checked ? '[x] ' : '[ ] '
                    case 'list': {
                        const props = token.ordered && Number.isSafeInteger(token.start)
                            ? { start: token.start } : null
                        return h(token.ordered ? 'ol' : 'ul', props, render(token.items, depth + 1))
                    }
                    case 'list_item': {
                        const body = nested()
                        if (token.task && !token.tokens?.some(item => item.type === 'checkbox')) {
                            body.unshift(token.checked ? '[x] ' : '[ ] ')
                        }
                        return h('li', null, body)
                    }
                    case 'table': {
                        const row = (tag, cells) => h('tr', null, cells.map(cell => {
                            if (--remaining < 0) throw new Error('Long table')
                            return h(tag, null, render(cell.tokens, depth + 1))
                        }))
                        return h('table', null, [
                            h('thead', null, [row('th', token.header)]),
                            h('tbody', null, token.rows.map(cells => row('td', cells))),
                        ])
                    }
                    case 'link': {
                        const href = safeDestination(token.href)
                        if (!href) return nested()
                        return h('a', {
                            href, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer',
                        }, nested())
                    }
                    case 'image': return text || '[Image]'
                    default: return typeof token.raw === 'string' ? token.raw : text
                }
            })
        }
        try {
            return render(marked.lexer(source))
        } catch {
            // Missing parser, unsupported extension or a malformed tree.
            return [source]
        }
    }

    return {
        name: 'PenguinChatMarkdown',
        props: { content: { type: String, default: '' } },
        render() {
            const source = typeof this.content === 'string' ? this.content : ''
            return h('div', { class: 'whitespace-pre-wrap markdown-content' }, children(source))
        },
    }
})()
