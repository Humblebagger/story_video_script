/** 偏好面板：用户层与作品层共用。读取、手改保存（带 lang）、开关、建议的采纳与忽略、清空要二次确认、进度与「线索还不够」、
 *  整理失败的提示、保存被内容检查拦下、英文界面。用桩后端代替偏好接口。跑法：npm test */
import { Window } from 'happy-dom'

const win = new Window({ url: 'http://localhost:5173' })
const g = globalThis as Record<string, unknown>
for (const k of ['window', 'document', 'navigator', 'location', 'HTMLElement',
                 'Element', 'Node', 'Event', 'CustomEvent', 'KeyboardEvent', 'getComputedStyle',
                 'localStorage', 'sessionStorage', 'PointerEvent', 'MouseEvent', 'matchMedia', 'ResizeObserver',
                 'DOMRect', 'MutationObserver', 'NodeFilter']) {
  Object.defineProperty(g, k, {
    value: (win as unknown as Record<string, unknown>)[k], writable: true, configurable: true,
  })
}
g.IS_REACT_ACT_ENVIRONMENT = true
g.requestAnimationFrame = (cb: (t: number) => void) => setTimeout(() => cb(performance.now()), 16) as unknown as number
g.cancelAnimationFrame = (id: number) => clearTimeout(id)

type Pref = Record<string, unknown>
const AT = '2026-12-05T00:00:00+00:00'
const base = (over: Pref = {}): Pref => ({
  enabled: true, gen_count: 12, next_at: 30, script: '整体偏好慢节奏', source: 'auto', suggestion: null,
  updated_at: null, last_error: null, last_error_msg: null, lang: 'zh', signals: 2, enough: false, ...over })
let me = base()
let novel = base({ gen_count: 37, next_at: 100, script: '多用近景', video: '冷色调，慢推' })
const calls: { method: string; path: string; body: Pref | null }[] = []
const mode = { blockSave: false, down: false, hold: null as Promise<void> | null, getHolds: [] as (Promise<void> | null)[] }
g.fetch = async (url: string, init?: { method?: string; body?: string }) => {
  const path = String(url).replace(/^\/api/, '')
  const method = init?.method ?? 'GET'
  const body = init?.body ? JSON.parse(init.body) as Pref : null
  calls.push({ method, path, body })
  const json = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)),
                                     text: async () => JSON.stringify(data) })
  const err = (status: number, detail: unknown) => ({
    ok: false, status, text: async () => JSON.stringify({ detail }), json: async () => ({ detail }) })
  const isNovel = path.startsWith('/novels/n1/preference')
  if (!isNovel && !path.startsWith('/me/preference')) return json({})      // 转换与出片接口：只记请求，供第 10 节看请求体
  if (mode.down) return err(503, { code: 'preference.storage_failed', params: {}, message: '偏好暂时无法读写，请稍后再试' })
  const rest = path.replace(/^\/novels\/n1\/preference|^\/me\/preference/, '').replace(/\?.*$/, '')
  const get = () => (isNovel ? novel : me)
  const set = (p: Pref) => { if (isNovel) novel = { ...novel, ...p }; else me = { ...me, ...p } }
  const both = (script: unknown, video: unknown) => ({ script, ...(isNovel ? { video } : {}) })
  if (rest === '' && method === 'GET') {
    const snap = { ...get() }                // 请求发出时的状态；getHolds 让某次读取晚点返回
    const h = mode.getHolds.shift()
    if (h) await h
    return json(snap)
  }
  if (rest === '' && method === 'PUT') {
    if (mode.blockSave) {
      return err(422, { code: 'preference.save_blocked',
                        params: { field: { t: 'ref', code: 'preference.field.script' },
                                  category: { t: 'ref', code: 'safety.category.sexual' } },
                        message: '偏好文字不符合使用规范，未保存（转换用；类别：色情）', ref: 'AB12CD34' })
    }
    set({ ...both(body!.script, body!.video), source: 'manual', suggestion: null })
    const snap = { ...get() }
    if (mode.hold) await mode.hold          // 测试里让请求悬着，模拟用户在请求期间继续输入
    return json(snap)
  }
  if (rest === '' && method === 'PATCH') {
    set({ enabled: body!.enabled })
    const snap = { ...get() }
    if (mode.hold) await mode.hold
    return json(snap)
  }
  if (rest === '/suggestion/accept' && method === 'POST') {
    const s = get().suggestion as Pref
    set({ ...both(s.script, s.video), source: 'auto', suggestion: null })
    return json(get())
  }
  if (rest === '/suggestion/dismiss' && method === 'POST') { set({ suggestion: null }); return json(get()) }
  if (rest === '/clear' && method === 'POST') {
    set({ ...both('', ''), gen_count: 0, next_at: isNovel ? 100 : 30, suggestion: null, source: 'auto' })
    return json(get())
  }
  throw new Error(`桩后端未实现的路径: ${method} ${path}`)
}

const { act } = await import('react')
const { createRoot } = await import('react-dom/client')
import type { ReactNode } from 'react'
const { I18nProvider } = await import('../src/i18n/index')
const { zh } = await import('../src/i18n/zh')
const { notice } = await import('../src/lib/notice')
const { PreferencePanel } = await import('../src/components/preference/PreferencePanel')

const must = (cond: boolean, msg: string) => { if (!cond) throw new Error('✗ ' + msg) }
const container = win.document.createElement('div')
win.document.body.appendChild(container)
let root = createRoot(container as unknown as HTMLElement)
const settle = async (ms = 30) => { await act(async () => { await new Promise((r) => setTimeout(r, ms)) }) }
const text = () => container.textContent ?? ''
const byId = (id: string) => container.querySelector(`[data-testid="${id}"]`)
const inDoc = (id: string) => win.document.querySelector(`[data-testid="${id}"]`)
const area = (id: string) => byId(id) as unknown as HTMLTextAreaElement
const click = async (el: unknown) => {
  await act(async () => {
    (el as EventTarget).dispatchEvent(new win.MouseEvent('click', { bubbles: true, cancelable: true }) as unknown as Event)
  })
  await settle()
}
const typeIn = async (el: unknown, value: string) => {
  await act(async () => {
    const ta = el as HTMLTextAreaElement
    Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value')!.set!.call(ta, value)
    ta.dispatchEvent(new win.Event('input', { bubbles: true }) as unknown as Event)
  })
}
const mount = async (node: ReactNode, locale: 'zh' | 'en' = 'zh') => {
  await act(async () => { root.unmount() })
  root = createRoot(container as unknown as HTMLElement)
  await act(async () => { root.render(<I18nProvider initial={locale}>{node}</I18nProvider>) })
  await settle()
}
const last = () => calls[calls.length - 1]

// 1. 用户层：读取带 lang；只有一个文字框；进度；没改动不能保存；收集说明；保存带 lang、不带 video
{
  await mount(<PreferencePanel />)
  must(calls[0].method === 'GET' && calls[0].path === '/me/preference?lang=zh', `读取，实为 ${calls[0].method} ${calls[0].path}`)
  must(!!byId('pref-user') && area('pref-script').value === '整体偏好慢节奏' && !byId('pref-video'), '用户层只有转换用文字')
  must(byId('pref-progress')!.textContent === '已生成 12 次，下次整理于 30 次', `进度，实为 ${byId('pref-progress')!.textContent}`)
  must((byId('pref-save') as unknown as HTMLButtonElement).disabled, '没改动时保存不可点')
  must(text().includes('收集了什么') && text().includes('最多 200 字') && text().includes('自动整理'), '收集说明与来源')
  await typeIn(area('pref-script'), '多用远景')
  must(!(byId('pref-save') as unknown as HTMLButtonElement).disabled, '改了就能保存')
  await click(byId('pref-save'))
  must(last().method === 'PUT' && last().path === '/me/preference', `保存，实为 ${last().method} ${last().path}`)
  must(last().body!.script === '多用远景' && last().body!.lang === 'zh' && !('video' in last().body!), '请求体带 lang、不带 video')
  must(text().includes('手动填写') && notice.log[notice.log.length - 1].kind === 'ok', '保存后来源变成手动填写')
  console.log('1. 用户层读取与保存 ✓')
}

// 2. 开关
{
  const box = byId('pref-enabled') as unknown as HTMLInputElement
  must(box.checked, '缺省开着')
  await act(async () => { box.click() })
  await settle()
  must(last().method === 'PATCH' && last().body!.enabled === false && last().body!.lang === 'zh', '关掉')
  must(!(byId('pref-enabled') as unknown as HTMLInputElement).checked, '界面跟着变')
  console.log('2. 开关 ✓')
}

// 3. 建议卡：采纳覆盖正文；忽略只收起卡片
{
  me = base({ script: '手写的', source: 'manual', suggestion: { script: '建议：多用推镜', at: AT } })
  await mount(<PreferencePanel />)
  must(byId('pref-suggestion')!.textContent!.includes('建议：多用推镜'), '建议卡')
  await click(byId('pref-accept'))
  must(last().path === '/me/preference/suggestion/accept' && last().method === 'POST', '采纳')
  must(area('pref-script').value === '建议：多用推镜' && !byId('pref-suggestion'), '采纳后正文换成建议、卡片收起')
  me = base({ script: '手写的', source: 'manual', suggestion: { script: '另一条建议', at: AT } })
  await mount(<PreferencePanel />)
  await click(byId('pref-dismiss'))
  must(last().path === '/me/preference/suggestion/dismiss', '忽略')
  must(area('pref-script').value === '手写的' && !byId('pref-suggestion'), '忽略不动正文')
  console.log('3. 建议 ✓')
}

// 4. 清空要二次确认：取消不发请求；确认后发
{
  await click(byId('pref-clear'))
  must(!!inDoc('confirm-dialog') && last().path !== '/me/preference/clear', '先出确认框')
  await click(inDoc('confirm-cancel'))
  must(last().path !== '/me/preference/clear', '取消不发请求')
  await click(byId('pref-clear'))
  await click(inDoc('confirm-ok'))
  must(last().path === '/me/preference/clear' && last().method === 'POST', '确认后清空')
  must(area('pref-script').value === '' && byId('pref-progress')!.textContent === '已生成 0 次，下次整理于 30 次', '清空后的界面')
  console.log('4. 清空 ✓')
}

// 5. 作品层：两段文字；进度写成 N/M；保存带两段
{
  await mount(<PreferencePanel nid="n1" />)
  must(last().path === '/novels/n1/preference?lang=zh', `读取，实为 ${last().path}`)
  must(!!byId('pref-novel') && area('pref-script').value === '多用近景' && area('pref-video').value === '冷色调，慢推', '两段文字')
  must(byId('pref-progress')!.textContent === '已生成 37/100', `进度，实为 ${byId('pref-progress')!.textContent}`)
  await typeIn(area('pref-video'), '暖色调')
  await click(byId('pref-save'))
  must(last().method === 'PUT' && last().body!.script === '多用近景' && last().body!.video === '暖色调', '保存两段')
  console.log('5. 作品层 ✓')
}

// 6. 「线索还不够」：到数了但用户动作不足才显示；整理失败按代码显示
{
  novel = base({ gen_count: 100, next_at: 100, video: '', enough: false, signals: 3, signals_missing: 2 })
  await mount(<PreferencePanel nid="n1" />)
  must(byId('pref-progress')!.textContent === '已生成 100/100 · 线索还不够（还差 2 条）', `到数但不够，实为 ${byId('pref-progress')!.textContent}`)
  novel = base({ gen_count: 100, next_at: 100, video: '', enough: true })
  await mount(<PreferencePanel nid="n1" />)
  must(!text().includes('线索还不够'), '够了不显示')
  novel = base({ video: '', last_error: 'x', last_error_msg: { code: 'preference.bad_output', params: {} } })
  await mount(<PreferencePanel nid="n1" />)
  must(byId('pref-error')!.textContent === zh.srv.preference.bad_output, `整理失败的提示，实为 ${byId('pref-error')?.textContent}`)
  console.log('6. 进度与失败提示 ✓')

  // 6b. 状态提示：开着已过阈值且够数 -> 整理中；关着已过阈值 -> 不会整理；没到数不显示；英文
  novel = base({ gen_count: 120, next_at: 100, video: '', enough: true, signals: 8, signals_missing: 0 })
  await mount(<PreferencePanel nid="n1" />)
  must(byId('pref-progress')!.textContent === '已生成 120/100 · 整理中或将在下次生成时整理', `整理中，实为 ${byId('pref-progress')!.textContent}`)
  novel = base({ gen_count: 120, next_at: 100, video: '', enough: true, enabled: false })
  await mount(<PreferencePanel nid="n1" />)
  must(byId('pref-progress')!.textContent === '已生成 120/100 · 已关闭，不会整理；重新打开后下次生成即整理', `关着，实为 ${byId('pref-progress')!.textContent}`)
  novel = base({ gen_count: 40, next_at: 100, video: '', enough: true, enabled: false })
  await mount(<PreferencePanel nid="n1" />)
  must(byId('pref-progress')!.textContent === '已生成 40/100', '没到数：只显示进度')
  novel = base({ gen_count: 120, next_at: 100, video: '', enough: false, signals_missing: 3 })
  await mount(<PreferencePanel nid="n1" />, 'en')
  must(byId('pref-progress')!.textContent === 'Generated 120/100 · Not enough signals yet (3 more needed)', `英文不够，实为 ${byId('pref-progress')!.textContent}`)
  novel = base({ gen_count: 120, next_at: 100, video: '', enough: true })
  await mount(<PreferencePanel nid="n1" />, 'en')
  must(byId('pref-progress')!.textContent === 'Generated 120/100 · Tidying up, or will tidy on the next generation', `英文整理中，实为 ${byId('pref-progress')!.textContent}`)
  novel = base({ gen_count: 120, next_at: 100, video: '', enough: true, enabled: false })
  await mount(<PreferencePanel nid="n1" />, 'en')
  must(byId('pref-progress')!.textContent === 'Generated 120/100 · Off, so nothing is tidied; turn it on and the next generation will tidy', `英文关着，实为 ${byId('pref-progress')!.textContent}`)
  console.log('6b. 状态提示 ✓')

  // 6c. 窗口重新获得焦点时再读一次（不轮询）；输入框有没保存的修改时不覆盖
  novel = base({ gen_count: 37, next_at: 100, video: '' })
  await mount(<PreferencePanel nid="n1" />)
  const n0 = calls.length
  novel = base({ gen_count: 38, next_at: 100, video: '' })
  await act(async () => { win.dispatchEvent(new win.Event('focus') as unknown as Event) })
  await settle()
  must(calls.length === n0 + 1 && last().method === 'GET', `焦点回来读一次，实为 ${calls.length - n0} 次`)
  must(byId('pref-progress')!.textContent === '已生成 38/100', '进度更新')
  await typeIn(area('pref-script'), '改了一半')
  novel = base({ gen_count: 39, next_at: 100, video: '' })
  await act(async () => { win.dispatchEvent(new win.Event('focus') as unknown as Event) })
  await settle()
  must(byId('pref-progress')!.textContent === '已生成 39/100' && area('pref-script').value === '改了一半', '进度更新、输入保留')
  // 两次刷新：先发出的那次后返回，状态不回退
  let releaseOld: () => void = () => {}
  mode.getHolds.push(new Promise<void>((r) => { releaseOld = r }), null)
  novel = base({ gen_count: 40, next_at: 100, video: '' })
  await act(async () => { win.dispatchEvent(new win.Event('focus') as unknown as Event) })      // 旧：悬着，带 40
  novel = base({ gen_count: 41, next_at: 100, video: '' })
  await act(async () => { win.dispatchEvent(new win.Event('focus') as unknown as Event) })      // 新：立刻返回 41
  await settle()
  must(byId('pref-progress')!.textContent === '已生成 41/100', '新响应先到')
  releaseOld()
  await settle()
  must(byId('pref-progress')!.textContent === '已生成 41/100', `旧响应晚到不回退，实为 ${byId('pref-progress')!.textContent}`)
  console.log('6c. 焦点刷新 ✓')
}

// 7. 保存被内容检查拦下：提示原因，输入的文字还在
{
  mode.blockSave = true
  await typeIn(area('pref-script'), '会被拦的文字')
  await click(byId('pref-save'))
  const n = notice.log[notice.log.length - 1]
  must(n.kind === 'err' && (n.description ?? '').includes('偏好文字不符合使用规范，未保存') && (n.description ?? '').includes('转换用')
    && (n.description ?? '').includes('AB12CD34') && !(n.description ?? '').includes('拒绝生成'),
    `拦截提示，实为 ${n.description}`)
  must(area('pref-script').value === '会被拦的文字', '输入不丢')
  mode.blockSave = false
  console.log('7. 保存被拦 ✓')
}

// 8. 读取失败有兜底；英文界面
{
  mode.down = true
  await mount(<PreferencePanel nid="n1" />)
  must(!!byId('pref-loading') && text().includes('偏好暂时无法读写'), `读取失败，实为 ${text()}`)
  mode.down = false
  novel = base({ gen_count: 37, next_at: 100, video: '' })
  await mount(<PreferencePanel nid="n1" />, 'en')
  must(last().path === '/novels/n1/preference?lang=en', '英文界面带 lang=en')
  must(byId('pref-progress')!.textContent === 'Generated 37/100' && !/[一-鿿]/.test(text().replace('整体偏好慢节奏', '')),
    `英文文案，实为 ${text()}`)
  console.log('8. 读取失败与英文 ✓')
}

// 9. 入口：侧边栏底部的「我的偏好」打开弹窗，弹窗里是用户层面板
{
  const { AppShell } = await import('../src/components/shell/AppShell')
  me = base()
  await mount(
    <AppShell username="amy" isAdmin={false} adminOpen={false} onToggleAdmin={() => {}} onLogout={() => {}}
              onNewNovel={() => {}} onOpenLocal={() => {}} crumbs={[]} service={{ down: false }}
              sidebar={<p>书架内容</p>} viewKey="a">
      <p>内容区</p>
    </AppShell>)
  must(!inDoc('pref-dialog'), '没点之前不出弹窗、不发请求')
  const before = calls.length
  await click(byId('sidebar-preference'))
  must(!!inDoc('pref-dialog') && !!inDoc('pref-user'), '弹窗里是用户层面板')
  must(calls.length === before + 1 && last().path === '/me/preference?lang=zh', '打开时才读取')
  must((win.document.body.textContent ?? '').includes('我的偏好'), '弹窗标题')
  console.log('9. 我的偏好入口 ✓')
}

// 10. 转换与出片请求带界面语言（整理出的偏好跟随它）
{
  const api = await import('../src/api')
  await mount(<PreferencePanel nid="n1" />, 'en')
  await api.convertChapter('n1', 'c1', {})
  must(last().path === '/novels/n1/chapters/c1/versions' && last().body!.lang === 'en', `转换，实为 ${JSON.stringify(last())}`)
  await api.runFilmClip('n1', 'c1', 'v1', 'S1')
  must(last().path.endsWith('/clips/S1/run') && last().body!.lang === 'en', `出一段，实为 ${JSON.stringify(last())}`)
  await api.runFilmClip('n1', 'c1', 'v1', 'S1', 12)
  must(last().body!.lang === 'en' && last().body!.expected_cny === 12, '带金额时也带 lang')
  await api.runFilmRest('n1', 'c1', 'v1', 30)
  must(last().path.endsWith('/render/run') && last().body!.lang === 'en' && last().body!.expected_cny === 30, '批量出片')
  await api.runFreeNode('n1', 'c1', 'v1', 'F01')
  must(last().path.endsWith('/free/F01/run') && last().body!.lang === 'en', '自由节点')
  console.log('10. 请求带语言 ✓')
}

// 11. 没保存的输入不丢：开关、忽略建议只更新其他字段，并提示有未保存的修改；采纳会覆盖，先二次确认
{
  me = base({ script: '服务器上的', source: 'manual', suggestion: { script: '建议：多用推镜', at: AT } })
  await mount(<PreferencePanel />)
  must(!byId('pref-dirty'), '没改动不提示')
  await typeIn(area('pref-script'), '写了一半')
  must(!!byId('pref-dirty') && byId('pref-dirty')!.textContent === zh.pref.unsaved, '改了就提示有未保存的修改')
  const box = byId('pref-enabled') as unknown as HTMLInputElement
  await act(async () => { box.click() })
  await settle()
  must(last().method === 'PATCH' && area('pref-script').value === '写了一半' && !!byId('pref-dirty'), '切开关不丢输入')
  await click(byId('pref-dismiss'))
  must(last().path.endsWith('/dismiss') && area('pref-script').value === '写了一半' && !byId('pref-suggestion'),
    '忽略建议不丢输入，卡片收起')
  me = base({ script: '服务器上的', source: 'manual', suggestion: { script: '建议：多用推镜', at: AT } })
  await mount(<PreferencePanel />)
  await typeIn(area('pref-script'), '又写了一半')
  const n = calls.length
  await click(byId('pref-accept'))
  must(!!inDoc('confirm-dialog') && calls.length === n, '有未保存改动时采纳先二次确认')
  await click(inDoc('confirm-cancel'))
  must(calls.length === n && area('pref-script').value === '又写了一半', '取消：不发请求、输入还在')
  await click(byId('pref-accept'))
  await click(inDoc('confirm-ok'))
  must(last().path.endsWith('/suggestion/accept') && area('pref-script').value === '建议：多用推镜' && !byId('pref-dirty'),
    '确认后采纳，正文换成建议')
  // 保存成功后不再提示
  await typeIn(area('pref-script'), '新写的')
  await click(byId('pref-save'))
  must(!byId('pref-dirty'), '保存后提示消失')
  // 英文
  await mount(<PreferencePanel />, 'en')
  await typeIn(area('pref-script'), 'draft')
  must(byId('pref-dirty')!.textContent === 'Unsaved changes', `英文提示，实为 ${byId('pref-dirty')?.textContent}`)
  console.log('11. 不丢未保存的输入 ✓')
}

// 12. 收集说明：写清关闭后仍记录线索、两层清空的区别；中英文同步
{
  const { en } = await import('../src/i18n/en')
  const z = zh.pref.about
  must(z.includes('关闭后仍会记录') && z.includes('选片') && z.includes('不注入') && z.includes('不整理') && z.includes('两层都关闭时不记'),
    `关闭的说明，实为 ${z}`)
  must(z.includes('用户层') && z.includes('作品层') && z.includes('抹掉') && z.includes('全部线索'), '清空的区别')
  const e = en.pref.about
  must(/still (record|log)/i.test(e) && /user level/i.test(e) && /novel level/i.test(e) && /erase|wipe/i.test(e),
    `英文说明，实为 ${e}`)
  console.log('12. 收集说明 ✓')
}

// 13. 切换界面语言会重新读取，但不冲掉没保存的输入；没改过的字段照常跟着服务端
{
  const { useI18n } = await import('../src/i18n/core')
  let setLoc: (l: 'zh' | 'en') => void = () => {}
  const Grab = () => { setLoc = useI18n().setLocale; return null }
  novel = base({ script: '服务器脚本', video: '服务器画面', source: 'manual' })
  await mount(<><Grab /><PreferencePanel nid="n1" /></>)
  await typeIn(area('pref-script'), '写了一半')
  novel = base({ script: '服务器脚本', video: '服务器画面', source: 'manual', lang: 'en' })
  await act(async () => { setLoc('en') })
  await settle()
  must(last().method === 'GET' && last().path === '/novels/n1/preference?lang=en', `切语言重读，实为 ${last().path}`)
  must(area('pref-script').value === '写了一半', `切语言保留草稿，实为 ${area('pref-script').value}`)
  must(byId('pref-dirty')?.textContent === 'Unsaved changes', '仍提示有未保存的修改')
  must(area('pref-video').value === '服务器画面', '没改过的字段跟着服务端')
  novel = base({ script: '服务器脚本', video: '新画面', source: 'manual' })
  await act(async () => { setLoc('zh') })
  await settle()
  must(area('pref-video').value === '新画面' && area('pref-script').value === '写了一半', '没改过的字段更新、改过的保留')
  console.log('13. 切语言保留草稿 ✓')
}

// 14. 保存进行中继续输入：响应回来后不丢；没再输入则回到干净
{
  me = base({ script: 'S0' })
  await mount(<PreferencePanel />)
  await typeIn(area('pref-script'), 'B')
  let release: () => void = () => {}
  mode.hold = new Promise<void>((r) => { release = r })
  await click(byId('pref-save'))
  await typeIn(area('pref-script'), 'C')
  release(); mode.hold = null
  await settle()
  must(me.script === 'B', '服务端存的是提交时的值')
  must(area('pref-script').value === 'C', `期间输入不丢，实为 ${area('pref-script').value}`)
  must(!!byId('pref-dirty'), '仍算未保存')
  await click(byId('pref-save'))
  must(me.script === 'C' && !byId('pref-dirty') && area('pref-script').value === 'C', '再保存后干净')
  console.log('14. 保存期间输入不丢 ✓')
}

// 15. 开关请求期间输入不丢（输入框原本干净或已有草稿都一样）
{
  me = base({ script: 'S0' })
  await mount(<PreferencePanel />)
  let release: () => void = () => {}
  mode.hold = new Promise<void>((r) => { release = r })
  const box = byId('pref-enabled') as unknown as HTMLInputElement
  await act(async () => { box.click() })
  await settle()
  await typeIn(area('pref-script'), 'E')
  release(); mode.hold = null
  await settle()
  must(me.enabled === false && area('pref-script').value === 'E' && !!byId('pref-dirty'), `干净时开关期间输入不丢，实为 ${area('pref-script').value}`)
  mode.hold = new Promise<void>((r) => { release = r })
  await act(async () => { (byId('pref-enabled') as unknown as HTMLInputElement).click() })
  await settle()
  await typeIn(area('pref-script'), 'F')
  release(); mode.hold = null
  await settle()
  must(me.enabled === true && area('pref-script').value === 'F' && !!byId('pref-dirty'), '有草稿时也不丢')
  console.log('15. 开关期间输入不丢 ✓')
}

// 16. 失败冷却期：不显示「整理中」，提示还需几次后重试；中英文
{
  novel = base({ gen_count: 120, next_at: 100, video: '', enough: true, retry_after_count: 4,
                 last_error: 'x', last_error_msg: { code: 'preference.bad_output', params: {} } })
  await mount(<PreferencePanel nid="n1" />)
  must(byId('pref-progress')!.textContent === '已生成 120/100 · 上次整理失败，再生成 4 次后重试', `冷却期，实为 ${byId('pref-progress')!.textContent}`)
  await mount(<PreferencePanel nid="n1" />, 'en')
  must(byId('pref-progress')!.textContent === 'Generated 120/100 · Last tidy failed; will retry after 4 more generations',
    `英文冷却期，实为 ${byId('pref-progress')!.textContent}`)
  novel = base({ gen_count: 120, next_at: 100, video: '', enough: true, retry_after_count: 0 })
  await mount(<PreferencePanel nid="n1" />)
  must(byId('pref-progress')!.textContent!.includes('整理中'), '冷却结束回到整理中')
  console.log('16. 冷却期提示 ✓')
}

console.log('\nALL PASS')
