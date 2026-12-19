import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import test from 'node:test'
import {runInNewContext} from 'node:vm'

const html=readFileSync(new URL('./docs/demo.html',import.meta.url),'utf8')
const [markup,script]=html.split(/<\/?script>/)

// Run the demo's handlers and renderer with only the DOM surfaces they use.
function feed(items){
 const elements=Object.fromEntries(Array.from(markup.matchAll(/\bid="([^"]+)"/g),([,id])=>[id,{
  value:'',checked:false,previousElementSibling:{},classList:{toggle(){}},setAttribute(){}
 }]))
 elements.basis={}
 elements.month={value:'2026-12',checkValidity:()=>true}
 elements['collect-from']={value:'2026-12-17'}
 elements['collect-to']={value:'2026-12-17'}
 elements['collection-range']={}
 elements.modal.showModal=()=>{elements.modal.open=true}
 elements.modal.close=()=>{elements.modal.open=false}
 elements.context.querySelector=()=>({getContext(){},isConnected:false})
 const document={
  documentElement:{dataset:{mode:'demo'}},getElementById:id=>elements[id],
  querySelectorAll:()=>[],addEventListener(){}
 }
 const calls=[]
 const app=runInNewContext(script+`
  save=()=>calls.push('save')
  api=command=>calls.push(command)
  ;({state,today,shift,render,action,filterSites,askGroups,digestInput,digestSections,savedDigest,setArchive:value=>archive=value,collectionDates,searchSites,sourceChoices,community,provider,publicURL,
     parseGroups,parseNoteTags,hasFeeds,searchGroups,dailyGroups,searchDescription,preferenceGroups,runLog,dailyCell,showDailyTrend,
     showRss:result=>{rssReview={...result,selection:[]};rssList()},
     pollStatus:status=>{api=async()=>status;return watchCollection()}})
 `,{document,calls,URL,window:{scrollTo(){}},matchMedia:()=>({matches:true}),setTimeout(){},clearTimeout(){}})
 app.state.items=items.map(({key,daysAgo=0,...fields})=>({
  key,title:'AI '+key,date:app.shift(app.today,-daysAgo),time:'09:00',s:'Zenn',
  posted:app.shift(app.today,-daysAgo)+'T07:30+09:00',
  url:'https://example.invalid/'+key,text:'本文',summary:'要約',tags:['活用事例'],
  saved:[],history:[],...fields
 }))
 app.render()
 const filter=elements['summary-filter']
 function select(value){
  assert.ok(markup.includes('<option value="'+value+'">'))
  filter.value=value
  filter.onchange()
 }
 const toggle=()=>select(filter.value==='excerpt'?'':'excerpt')
 const site=name=>app.action('site-'+app.filterSites().indexOf(name))
 const cards=()=>Array.from(elements.list.innerHTML.matchAll(/data-key="([^"]+)"/g),m=>m[1])
 const picks=()=>Array.from(elements.digest.innerHTML.matchAll(/data-pick="([^"]+)"/g),m=>m[1])
 return {...app,elements,filter,select,toggle,site,cards,picks,calls}
}

test('抜粋の要約成功分だけを候補と詳細に表示し、解除で元の一覧に戻る',()=>{
 const ui=feed([
  {key:'full',fullText:true,excerpt:false},
  {key:'first',excerpt:true},
  {key:'missing',excerpt:true,summary:''},
  {key:'blank',excerpt:true,summary:'  '},
  {key:'failed',excerpt:true,summaryFailed:true,summary:'前回の要約'},
  {key:'legacy',fullText:false},
  {key:'second',excerpt:true,s:'Qiita'}
 ])
 const before=JSON.stringify(ui.state)
 const all=['full','first','missing','blank','failed','legacy','second']
 assert.deepEqual(ui.cards(),all)
 assert.match(ui.elements.detail.innerHTML,/<h3>AI full<\/h3>/)
 ui.toggle()
 assert.deepEqual(ui.cards(),['first','second'])
 assert.equal(ui.elements.count.textContent,'2件')
 assert.match(ui.elements.sources.innerHTML,/Zenn<\/span><span>1<\/span>/)
 assert.deepEqual(ui.picks(),['first','second'])
 assert.match(ui.elements.detail.innerHTML,/<h3>AI first<\/h3>/)
 assert.deepEqual(Array.from(ui.digestInput(ui.today).ready,x=>x.key),['full','first','legacy','second'])
 ui.toggle()
 assert.deepEqual(ui.cards(),all)
 assert.equal(JSON.stringify(ui.state),before)
 assert.deepEqual(ui.calls,[])
})

test('取得元と日付を組み合わせ、0件でも条件を維持して抜粋のみを解除できる',async()=>{
 const ui=feed([
  {key:'full',s:'Qiita'},
  {key:'today',excerpt:true},
  {key:'previous',s:'Qiita',daysAgo:1,excerpt:true},
  {key:'other',daysAgo:1,excerpt:true}
 ])
 ui.toggle()
 await ui.site('Qiita')
 assert.deepEqual(ui.cards(),[])
 assert.equal(ui.elements.count.textContent,'0件')
 assert.deepEqual(ui.picks(),[])
 assert.doesNotMatch(ui.elements.detail.innerHTML,/<h3>/)
 assert.equal(ui.elements['excerpt-filter'].hidden,false)
 ui.toggle()
 assert.deepEqual(ui.cards(),['full'])
 ui.toggle()
 await ui.action('prev')
 assert.deepEqual(ui.cards(),['previous'])
 assert.deepEqual(ui.picks(),['previous'])
 assert.match(ui.elements.detail.innerHTML,/<h3>AI previous<\/h3>/)
 await ui.site('')
 assert.deepEqual(ui.cards(),['previous','other'])
 assert.deepEqual(ui.calls,[])
})

test('フィードの絞り込みを他の画面に持ち込まない',async()=>{
 for(const action of ['mode-star','mode-spark','mode-trend','mode-ask','search']){
  const ui=feed([{key:'full',star:true,history:[{stamp:'09:01',points:[]}]}])
  ui.toggle()
  assert.deepEqual(ui.cards(),[])
  ui.elements.term.value='full'
  await ui.action(action)
  assert.equal(ui.elements['excerpt-filter'].hidden,true)
  if(action==='mode-ask')assert.deepEqual(Array.from(ui.askGroups()[0].keys),['full'])
  else assert.match(ui.elements.list.innerHTML,/AI full/)
 }
})

test('要約状態を切り替えると対象が重複せず、ダイジェストの対象は変わらない',()=>{
 const ui=feed([
  {key:'full'},
  {key:'partial',excerpt:true},
  {key:'failed',summaryFailed:true,summary:''},
  {key:'retry',summaryFailed:true,excerpt:true,summary:'前回の要約'},
  {key:'waiting',summary:'  '},
  {key:'empty',text:'  ',summary:''}
 ])
 const before=JSON.stringify(ui.state)
 assert.equal(ui.filter.value,'')
 assert.equal(ui.elements.count.textContent,'6件')
 for(const [value,keys] of [
  ['failed',['failed','retry']],['unsummarized',['waiting']],['missing',['empty']],['excerpt',['partial']]
 ]){
  ui.select(value)
  assert.deepEqual(ui.cards(),keys)
  assert.equal(ui.elements.count.textContent,keys.length+'件')
  assert.ok(ui.elements.detail.innerHTML.includes('<h3>AI '+keys[0]+'</h3>'))
  assert.deepEqual(ui.picks(),value==='excerpt'?['partial']:[])
  assert.deepEqual(Array.from(ui.digestInput(ui.today).ready,x=>x.key),['full','partial'])
 }
 assert.equal(JSON.stringify(ui.state),before)
 assert.deepEqual(ui.calls,[])
})

test('旧データと空白だけの入力を区別し、0件から解除しても日付と取得元を保つ',async()=>{
 const ui=feed([
  {key:'today',summary:''},
  {key:'old',daysAgo:1,summary:undefined},
  {key:'blank',daysAgo:1,summary:'',text:'  ',summaryFailed:true},
  {key:'none',daysAgo:1,summary:undefined,text:undefined},
  {key:'valid',daysAgo:1,text:'',summary:'保存済み'},
  {key:'other',daysAgo:1,s:'Qiita',summaryFailed:true}
 ])
 await ui.action('prev')
 await ui.site('Zenn')
 ui.select('missing')
 assert.deepEqual(ui.cards(),['blank','none'])
 assert.match(ui.elements.list.innerHTML,/入力不足/)
 ui.select('unsummarized')
 assert.deepEqual(ui.cards(),['old'])
 ui.select('failed')
 assert.deepEqual(ui.cards(),[])
 assert.doesNotMatch(ui.elements.detail.innerHTML,/<h3>/)
 assert.match(ui.elements.list.innerHTML,/data-act="clear-summary-filter"/)
 await ui.action('clear-summary-filter')
 assert.equal(ui.filter.value,'')
 assert.deepEqual(ui.cards(),['old','blank','none','valid'])
 ui.select('missing')
 await ui.action('mode-star')
 await ui.action('mode-feed')
 assert.equal(ui.filter.value,'')
 assert.deepEqual(ui.cards(),['today'])
 assert.deepEqual(ui.calls,[])
})

test('日別ダイジェストの対象外一覧は日付だけを共有し、開閉してもフィードを変えない',async()=>{
 const ui=feed([
  {key:'other-day',summary:''},
  {key:'full',daysAgo:1},
  {key:'excerpt',daysAgo:1,s:'Qiita',excerpt:true},
  {key:'failed',daysAgo:1,summary:'',summaryFailed:true},
  {key:'retry',daysAgo:1,s:'Qiita',summary:'前回の要約',summaryFailed:true},
  {key:'waiting',daysAgo:1,summary:' '},
  {key:'empty',daysAgo:1,s:'Qiita',text:' ',summary:'',summaryFailed:true}
 ])
 await ui.action('prev')
 await ui.site('Zenn')
 ui.select('failed')
 const {digest,modal}=ui.elements
 const before=JSON.stringify(ui.state)
 assert.deepEqual(ui.cards(),['failed'])
 assert.match(digest.innerHTML,/全取得元の6件中2件が対象/)
 assert.match(digest.innerHTML,/対象外4件/)
 const day=ui.shift(ui.today,-1)
 assert.deepEqual(Array.from(ui.digestInput(day).ready,x=>x.key),['full','excerpt'])
 await ui.action('digest-exclusions')
 assert.equal(modal.open,true)
 assert.ok(modal.innerHTML.includes(day))
 assert.match(modal.innerHTML,/要約失敗2件・未要約1件・入力不足1件/)
 assert.deepEqual(Array.from(modal.innerHTML.matchAll(/<li><small>(.*?)<\/small>(.*?)<\/li>/g),m=>m.slice(1)),[
  ['Zenn・要約失敗','AI failed'],['Qiita・要約失敗','AI retry'],
  ['Zenn・未要約','AI waiting'],['Qiita・入力不足','AI empty']
 ])
 await ui.action('close')
 assert.equal(modal.open,false)
 ui.render()
 assert.equal(ui.filter.value,'failed')
 assert.deepEqual(ui.cards(),['failed'])
 ui.select('')
 assert.deepEqual(ui.cards().sort(),['failed','full','waiting'])
 assert.equal(JSON.stringify(ui.state),before)
 assert.deepEqual(ui.calls,[])
})

test('全件対象外でも開けて、要約後に開き直すと最新の内訳に変わる',async()=>{
 const ui=feed([
  {key:'a',summary:'',title:'<記事>'},
  {key:'b',summary:'',text:'',title:' ',url:'https://example.invalid/b'}
 ])
 const {digest,modal}=ui.elements
 assert.match(digest.innerHTML,/data-act="digest" disabled/)
 assert.match(digest.innerHTML,/data-act="digest-exclusions"/)
 await ui.action('digest-exclusions')
 assert.match(modal.innerHTML,/要約失敗0件・未要約1件・入力不足1件/)
 assert.match(modal.innerHTML,/&lt;記事&gt;/)
 assert.ok(modal.innerHTML.includes('https://example.invalid/b'))
 await ui.action('close')
 ui.state.items[0].summary='要約済み'
 ui.render()
 await ui.action('digest-exclusions')
 assert.match(modal.innerHTML,/要約失敗0件・未要約0件・入力不足1件/)
 assert.doesNotMatch(modal.innerHTML,/&lt;記事&gt;/)
 await ui.action('close')
 ui.state.items[1].summary='要約済み'
 ui.render()
 assert.match(digest.innerHTML,/全取得元の2件中2件が対象/)
 assert.match(digest.innerHTML,/対象外0件/)
 assert.doesNotMatch(digest.innerHTML,/data-act="digest-exclusions"/)
 assert.deepEqual(ui.calls,[])
})

test('投稿の境界をカレンダー、フィード、話題、ダイジェストと質問で共有する',async()=>{
 const ui=feed([
  {key:'early',posted:'2026-12-16T07:59:59+09:00'},
  {key:'start',posted:'2026-12-16T15:00Z',s:'Qiita'},
  {key:'end',posted:'2026-12-17T07:59+09:00',summaryFailed:true},
  {key:'next',posted:'2026-12-18T00:00+09:00'},
  {key:'unknown',posted:'2026-12-17T08:00'},
  {key:'day',posted:'2026-12-16'},
  {key:'missing',posted:''}
 ])
 const before=JSON.stringify(ui.state)
 assert.deepEqual(ui.cards(),['end','start'])
 assert.match(ui.elements.sources.innerHTML,/Qiita<\/span><span>1件?<\/span>/)
 assert.deepEqual(Array.from(ui.digestInput(ui.today).ready,x=>x.key),['start'])
 await ui.action('days')
 const {modal,basis}=ui.elements
 assert.match(modal.innerHTML,/投稿日（日本時間）/)
 assert.match(modal.innerHTML,/2026-12-17分 2件 進行中/)
 assert.match(modal.innerHTML,/aria-label="2026-12-18分 1件"[^>]* disabled/)
 assert.match(ui.elements['period-bar'].innerHTML,/2026-12-17 00:00以上〜2026-12-18 00:00未満/)
 await ui.site('Qiita')
 await ui.action('days')
 assert.match(modal.innerHTML,/2026-12-17分 1件/)
 await ui.action('jump',null,{dataset:{day:'2026-12-17'}})
 assert.deepEqual(ui.cards(),['start'])
 await ui.site('')
 await ui.action('mode-trend')
 const html=ui.elements.list.innerHTML
 assert.match(html,/前期 1件 → 今期 2件/)
 for(const key of ['start','end','early'])assert.ok(html.includes('AI '+key))
 assert.doesNotMatch(html,/AI (unknown|next|missing|day)/)
 await ui.action('mode-ask')
 ui.elements['ask-from'].value=ui.elements['ask-to'].value=ui.today
 ui.elements['ask-compare'].checked=true
 assert.deepEqual(Array.from(ui.askGroups(),g=>Array.from(g.keys)),[['start','end'],['early']])
 await ui.action('mode-feed')
 await ui.action('unknown')
 assert.deepEqual(ui.cards().sort(),['day','missing','unknown'])
 assert.equal(ui.elements.digest.innerHTML,'')
 basis.onchange({target:{value:'acquired'}})
 assert.equal(ui.cards().length,7)
 assert.equal(ui.digestInput(ui.today).total,7)
 assert.equal(JSON.stringify(ui.state),before)
 assert.deepEqual(ui.calls,[])
})

test('取得結果と記事数を分け、未確認の日や時刻設定の違いを成功と表示しない',async()=>{
 const ui=feed([{key:'a'}])
 const run={first:'2026-12-12',last:'2026-12-17',clock:'08:00',closed:'2026-12-17',kind:'定期実行',
  stamp:'2026-12-17 08:05',observed:['2026-12-14','2026-12-17'],sources:['Qiita','Zenn'],problems:{}}
 ui.state.trackedAfter='2026-12-10'
 ui.state.collectionHistory=[
  {...run,first:'2026-12-17',problems:{Qiita:'<通信失敗>'}},
  {...run,first:'2026-12-16',last:'2026-12-16',problems:{Qiita:'失敗',Zenn:'失敗'}},
  {...run,first:'2026-12-15',last:'2026-12-15',clock:'06:00',observed:['2026-12-15']},
  {...run,first:'2026-12-13',last:'2026-12-13',closed:'2026-12-12'},run]
 await ui.action('days')
 const html=ui.elements.modal.innerHTML
 for(const text of ['17分 1件 進行中 一部失敗','16分 0件 失敗','15分 0件 未確認','14分 0件 成功',
  '13分 0件 途中まで','11分 0件 未実行','10分 0件 記録なし','Qiita　&lt;通信失敗&gt;'])assert.ok(html.includes(text),text)
 assert.match(html,/2026-12-16 08:00以上〜2026-12-17 08:00未満/)
 assert.doesNotMatch(html,/<通信失敗>/)
 ui.elements.basis.onchange({target:{value:'acquired'}})
 await ui.action('days')
 assert.doesNotMatch(ui.elements.modal.innerHTML,/取得日を選ぶ|一部失敗|未実行/)
 assert.deepEqual(ui.calls,[])
})

test('取得時刻の引用符を読み上げ用の属性に閉じ込める',async()=>{
 const ui=feed([])
 const clock='08:00" data-extra="unexpected'
 ui.state.settings.daily.time=clock
 ui.state.collectionHistory=[{first:ui.today,last:ui.today,clock,legacy:'以前の履歴'}]
 await ui.action('days')
 assert.match(ui.elements.modal.innerHTML,/08:00&quot; data-extra=&quot;unexpectedまで/)
 assert.doesNotMatch(ui.elements.modal.innerHTML,/data-extra="unexpected/)
})

test('日付指定の履歴は定期取得の時刻を変えても暦日の範囲で表示する',async()=>{
 const ui=feed([{key:'late',posted:'2026-12-16T23:59:59+09:00'}])
 ui.state.settings.daily.time='09:30'
 ui.state.collectionHistory=[{first:'2026-12-16',last:'2026-12-16',clock:null,closed:'2026-12-16',
  kind:'手動・現在の条件',stamp:'2026-12-17 09:05',observed:['2026-12-16'],sources:['Zenn'],problems:{}}]
 await ui.action('days')
 await ui.action('jump',null,{dataset:{day:'2026-12-16'}})
 assert.deepEqual(ui.cards(),['late'])
 await ui.action('days')
 assert.match(ui.elements.modal.innerHTML,/16分 1件 成功/)
 assert.match(ui.elements.modal.innerHTML,/2026-12-16 00:00以上〜2026-12-17 00:00未満/)
 assert.deepEqual(ui.calls,[])
})

test('カレンダーで1日と月をまたぐ期間を選び、確認画面を閉じるまで送信しない',async()=>{
 const ui=feed([])
 assert.equal(ui.collectionDates().basis,'posted')
 const pick=day=>ui.action('pick-day',null,{dataset:{day}})
 const {modal}=ui.elements
 await ui.action('days')
 await ui.action('start-pick')
 await pick('2026-12-03')
 await ui.action('review-period')
 assert.equal(modal.innerHTML.match(/value="2026-12-03"/g)?.length,2)
 await ui.action('close')
 await ui.action('days')
 await ui.action('start-pick')
 await pick('2026-12-02')
 await ui.action('month-prev')
 await pick('2026-11-30')
 await ui.action('review-period')
 assert.match(modal.innerHTML,/id="collect-from"[^>]+value="2026-11-30"/)
 assert.match(modal.innerHTML,/id="collect-to"[^>]+value="2026-12-02"/)
 await ui.action('close')
 assert.deepEqual(ui.calls,[])
})

test('本文取得の未解決分だけを日別に選べ、確認やキャンセルでは送信しない',async()=>{
 const ui=feed([])
 const entry={site:'Qiita',stamp:'2026-12-17 09:01',posted:'2026-12-17T08:00+09:00',
  reason:'HTTP 503',retry:'自動再試行なし'}
 ui.state.articleFailures={
  a:{...entry,url:'https://qiita.com/user/items/a'},
  b:{...entry,url:'https://qiita.com/user/items/b',day:ui.today,posted:''},
  c:{...entry,url:'https://qiita.com/user/items/c',posted:'2026-12-16T23:59+09:00'}}
 const {modal}=ui.elements
 const open=(act,retry)=>ui.action(act,null,{dataset:{day:ui.today,retry}})
 await ui.action('days')
 assert.match(modal.innerHTML,/17分 0件 進行中 未解決2件/)
 await open('retry-list')
 assert.match(modal.innerHTML,/HTTP 503/)
 assert.match(modal.innerHTML,/投稿時刻不明のため、取得対象の終了日/)
 ui.state.articleFailures.b.dayFromRetry=true
 await open('retry-list')
 assert.match(modal.innerHTML,/投稿時刻と元の取得期間が不明なため、再取得した日/)
 assert.doesNotMatch(modal.innerHTML,/items\/c/)
 await open('retry-review','a')
 assert.match(modal.innerHTML,/items\/a/)
 assert.doesNotMatch(modal.innerHTML,/items\/b/)
 await ui.action('close')
 await open('retry-review')
 assert.match(modal.innerHTML,/再取得する2件/)
 assert.match(modal.innerHTML,/items\/b/)
 assert.doesNotMatch(modal.innerHTML,/items\/c/)
 await ui.action('close')
 assert.deepEqual(ui.calls,[])
})

test('保存済みの投稿は日本時間の0時で分け、定期取得の時刻変更に影響されない',async()=>{
 const ui=feed([
  {key:'before',posted:'2026-12-16T23:59:59+09:00'},
  {key:'midnight',posted:'2026-12-17T00:00+09:00'},
  {key:'later',posted:'2026-12-17T08:29+09:00'},
  {key:'at',posted:'2026-12-17T08:30+09:00'}
 ])
 assert.deepEqual(ui.cards(),['at','later','midnight'])
 ui.state.settings.daily.time='08:30'
 ui.render()
 assert.deepEqual(ui.cards(),['at','later','midnight'])
 await ui.action('prev')
 assert.deepEqual(ui.cards(),['before'])
 delete ui.state.settings.daily
 ui.render()
 await ui.action('next')
 assert.deepEqual(ui.cards(),['at','later','midnight'])
 assert.deepEqual(ui.calls,[])
})

test('質問で開始日だけ指定したときは進行中の期間までを対象とする',async()=>{
 const ui=feed([
  {key:'open',posted:'2026-12-17T08:00:00.1+0900'},
  {key:'later',posted:'2026-12-18T08:00+09:00'},
  {key:'unknown',posted:''}
 ])
 await ui.action('mode-ask')
 ui.elements['ask-from'].value=ui.today
 assert.deepEqual(Array.from(ui.askGroups()[0].keys),['open'])
 ui.elements['ask-from'].value=''
 assert.deepEqual(Array.from(ui.askGroups()[0].keys),['open','later','unknown'])
})

test('noteを選んだ時だけ公開検索し、選択解除後も保存した記事を絞り込める',async()=>{
 const ui=feed([{key:'note1',s:'note'},{key:'other'}])
 const prefs=ui.state.settings
 const noteInput=()=>ui.sourceChoices(prefs,ui.community).match(/title="note\.com"><input([^>]*)>note<\/label>/)[1]
 assert.doesNotMatch(noteInput(),/\bchecked\b/)
 assert.ok(!ui.searchSites(prefs).includes('note'))
 prefs.sites.push('note')
 assert.match(noteInput(),/\bchecked\b/)
 assert.ok(ui.searchSites(prefs).includes('note'))
 const u=ui.publicURL('https://note.com/dev/n/n0123456789ab/?referrer=feed#section')
 assert.equal(u.href,'https://note.com/dev/n/n0123456789ab')
 assert.equal(ui.provider(u),'note')
 prefs.sites.pop()
 assert.ok(!ui.searchSites(prefs).includes('note'))
 await ui.site('note')
 assert.deepEqual(ui.cards(),['note1'])
})

test('noteのタグは公開検索と併用でき、選択を外すと休止する',()=>{
 const ui=feed([])
 const prefs={sites:['note'],noteTags:ui.parseNoteTags('ClaudeCode、 Python\nTTS, Python\n動画生成')}
 assert.deepEqual(structuredClone(prefs.noteTags),[['ClaudeCode','Python'],['TTS'],['動画生成']])
 assert.ok(ui.hasFeeds(prefs))
 assert.match(ui.searchDescription(prefs,[]),/noteのタグ別RSS.*4タグ/)
 assert.match(ui.searchDescription(prefs,[['Codex']]),/最大1回.*Codex.*ClaudeCode/)
 prefs.sites=['X']
 assert.equal(ui.hasFeeds(prefs),false)
 assert.doesNotMatch(ui.searchDescription(prefs,[]),/ClaudeCode/)
 for(const s of ['../x','a,b,c,d,e,f,g,h,i','a\nb\nc\nd','x'.repeat(81),'#タグ'])
  assert.throws(()=>ui.parseNoteTags(s))
})

test('追加語を行ごとにまとめ、直接フィードを検索回数から除く',()=>{
 const ui=feed([])
 const groups=ui.parseGroups('Python、Codex\n TTS, python\n\n画像生成, 動画生成')
 const prefs={includeGroups:groups,include:groups.flat(),exclude:['画像'],auto:false,
  sites:['note','X','Qiita'],feeds:[{kind:'qiitaTags',name:'python'}]}
 const rows=ui.searchGroups(prefs)
 assert.deepEqual(structuredClone(rows),[['python','codex'],['tts'],['動画生成']])
 const preview=ui.searchDescription(prefs,rows)
 assert.match(preview,/最大6回/)
 assert.match(preview,/note・X/)
 assert.doesNotMatch(preview,/Qiita|画像生成/)
 assert.match(preview,/3行目　動画生成/)
 assert.doesNotMatch(ui.searchDescription(prefs,[['<b>test']]),/<b>test/)
})

test('行と語の上限、ORと空白を含む350文字の境界を保存前に確認する',()=>{
 const {parseGroups}=feed([])
 assert.equal(parseGroups('a,b,c,d,e,f,g,h\ni\nj').flat().length,10)
 assert.throws(()=>parseGroups('a,b,c,d,e,f,g,h,i'),/8語/)
 assert.throws(()=>parseGroups('a\nb\nc\nd'),/3行/)
 assert.equal(parseGroups('a,'+'𠮷'.repeat(345))[0].length,2)
 assert.throws(()=>parseGroups('a,'+'𠮷'.repeat(346)),/350文字/)
})

test('推測より後の行の追加語を優先し、取込投稿の語と保存後の変更を日次検索に混ぜない',()=>{
 const ui=feed([1,2,3,4].map(n=>({key:String(n),title:'記事'+n,star:true,
  saved:n>2?['ストック']:[],tags:n>2?['private']:['public','tts','blocked']})))
 const prefs=ui.state.settings
 prefs.includeGroups=ui.parseGroups('a,b,c,d,e,f,g\ntts')
 prefs.include=prefs.includeGroups.flat()
 prefs.auto=true
 prefs.exclude=['blocked']
 const daily={publicTermsOnly:true,terms:ui.searchGroups()}
 const expected=[['a','b','c','d','e','f','g','public'],['tts']]
 assert.deepEqual(structuredClone(daily.terms),expected)
 ui.state.items[0].star=false
 assert.ok(!ui.searchGroups().flat().includes('public'))
 assert.deepEqual(structuredClone(ui.dailyGroups(daily)),expected)
 assert.deepEqual(structuredClone(ui.dailyGroups({terms:['private','tts']})),[['tts']])
 assert.deepEqual(structuredClone(ui.dailyGroups({publicTermsOnly:true,terms:['a','b']})),[['a','b']])
})

test('PC内のおすすめでは9語目以降の追加語も使い、取込由来の推測語は公開検索に出さない',()=>{
 const ui=feed([1,2].map(n=>({key:String(n),title:'記事'+n,saved:['ストック'],tags:['private']})))
 const prefs=ui.state.settings
 prefs.includeGroups=ui.parseGroups('a,b,c,d,e,f,g,h\n音声生成\n画像生成,動画生成')
 prefs.include=prefs.includeGroups.flat()
 prefs.auto=true
 const local=ui.preferenceGroups(prefs,ui.state.items).flat()
 for(const term of ['音声生成','画像生成','動画生成','private'])assert.ok(local.includes(term))
 assert.deepEqual(structuredClone(ui.searchGroups().flat()),structuredClone(prefs.include))
})

test('公式RSSを有効にした選択先だけを表示し、公開検索回数を維持する',()=>{
 const {searchDescription}=feed([])
 const prefs={sites:['OpenAI','Mistral AI','note','Anthropic']}
 const rows=[['code'],['voice'],['image']]
 assert.doesNotMatch(searchDescription(prefs,rows),/公式RSS/)
 prefs.officialRss=true
 const html=searchDescription(prefs,rows)
 assert.match(html,/最大12回/)
 assert.match(html,/公式RSS<\/b>　OpenAI・Mistral AI（各1回）/)
 assert.doesNotMatch(searchDescription(prefs,[]),/公式RSS/)
 prefs.sites=['Google DeepMind']
 assert.match(searchDescription(prefs,rows),/公式RSS<\/b>　Google DeepMind（各1回）/)
})

test('取得元の最新結果と履歴に候補の内訳を表示し、古い履歴を維持する',()=>{
 const {runLog}=feed([])
 const details='検索候補3件・RSS候補2件・対象外URL1件・期間外2件'
 const html=runLog({OpenAI:{success:true,details}},[{message:details},{message:'取得0件'}])
 assert.equal(html.split(details).length,3)
 assert.match(html,/取得0件/)
})

test('日次の比較で新着0件、未実行、記録なし、要約の試行なしを区別する',()=>{
 const {dailyCell}=feed([])
 const record={fetched:3,added:0,summaries:2,summaryFailures:1,stats:{検索候補:0,RSS候補:12}}
 assert.equal(dailyCell(record,'added'),0)
 assert.equal(dailyCell(record,'検索候補'),0)
 assert.equal(dailyCell(record,'RSS候補'),12)
 assert.equal(dailyCell({...record,stats:{}},'RSS候補'),'—')
 assert.equal(dailyCell(record,'rate'),'50%')
 assert.equal(dailyCell({...record,summaries:0,summaryFailures:0},'rate'),'—')
 assert.equal(dailyCell({outcome:'中断のため未実行'},'added'),'未実行')
})

test('公式RSSの未保存率は全件保存と該当なし、照合失敗、履歴なし、未実行を区別する',()=>{
 const {dailyCell}=feed([])
 const cell=rssCheck=>dailyCell({fetched:0,stats:{RSS候補:12},rssCheck},'rssMissing')
 assert.equal(cell({total:4,missing:1}),'25%')
 assert.equal(cell({total:3,missing:1}),'33.3%')
 assert.equal(cell({total:3000,missing:1}),'0.1%未満')
 assert.equal(cell({total:4,missing:0}),'0%')
 assert.equal(cell({total:0,missing:0}),'該当なし')
 assert.equal(cell(null),'照合失敗')
 assert.equal(cell(undefined),'—')
 assert.equal(dailyCell({outcome:'中断のため未実行'},'rssMissing'),'未実行')
})

test('未保存率から対象件数と取得元全体の除外理由を開き、表示を切り替える',()=>{
 const {elements,showDailyTrend}=feed([])
 elements['daily-trend']={}
 const grid=elements['daily-grid']={querySelector:()=>null}
 const info=elements['daily-info']={scrollIntoView(){}}
 const note=elements['rss-metric-note']={}
 const metric=elements['daily-metric']={value:'rssMissing',selectedOptions:[{text:'公式RSS未保存率'}]}
 const record={outcome:'取得成功',fetched:7,added:3,updated:0,failures:0,summaries:3,summaryFailures:0,
  duplicates:0,skippedBodies:0,unknown:0,stats:{RSS候補:12,除外語:1,期間外:6},rssCheck:{total:4,missing:1}}
 showDailyTrend([{day:'2026-12-19',clock:'08:00',sites:{OpenAI:record}}])
 assert.equal(note.hidden,false)
 assert.match(grid.innerHTML,/class="problem".*>25%<\/button>/)
 grid.onclick({target:{closest:()=>({dataset:{run:'0',site:'0'},setAttribute(){}})}})
 assert.doesNotMatch(info.innerHTML,/公開検索の内訳/)
 assert.match(info.innerHTML,/未保存1件／対象4件（25%）.*RSS候補12件.*取得元全体.*期間外.*6件.*除外語.*1件/)
 metric.value='rate'
 metric.onchange()
 assert.equal(note.hidden,true)
 assert.match(grid.innerHTML,/>100%<\/button>/)
})

test('取得状況の更新で日次履歴が届き、選んだ日の内訳を開ける',async()=>{
 const {elements,showDailyTrend,pollStatus}=feed([])
 const trend=elements['daily-trend']={}
 showDailyTrend()
 assert.match(trend.innerHTML,/日次取得が完了すると/)
 elements.modal.open=true
 elements['run-log']={isConnected:true}
 elements['run-next']={}
 const grid=elements['daily-grid']={querySelector:()=>null}
 const info=elements['daily-info']={scrollIntoView(){}}
 const metric=elements['daily-metric']={value:'added',selectedOptions:[{text:'新着'}]}
 const record={outcome:'取得失敗',fetched:3,added:2,updated:0,failures:1,summaries:2,summaryFailures:1,
  duplicates:0,skippedBodies:0,unknown:0,stats:{検索候補:4,期間外:1}}
 record.searchGroups=[{candidates:4,selected:1},null,{candidates:0,selected:0}]
 const dailyHistory=[{day:'2026-12-19',clock:'08:00',sites:{note:record}},
  {day:'2026-12-18',clock:'08:00',sites:{OpenAI:{outcome:'中断のため未実行'}}}]
 await pollStatus({active:null,version:2,schedule:{state:'disabled'},sites:{},runs:[],dailyHistory})
 assert.match(grid.innerHTML,/12\/19.*note.*>2 !<.*対象外.*OpenAI.*未実行/)
 metric.value='rate'
 metric.onchange()
 assert.match(grid.innerHTML,/>50% !</)
 grid.onclick({target:{closest:()=>({dataset:{run:'0',site:'0'},setAttribute(){}})}})
 assert.match(info.innerHTML,/公開検索の内訳.*1行目　候補4件・選別後1件.*2行目　記録なし.*3行目　候補0件・選別後0件/)
 assert.match(info.innerHTML,/2026-12-19 note.*取得失敗1件.*要約成功1件／2件.*検索候補4件・期間外1件/)
})

test('公式RSSの候補と選択内容を確認するだけでは取得を始めない',async()=>{
 const {elements,showRss,action,calls}=feed([])
 const site='OpenAI',posted='2026-12-18T09:00+09:00'
 const entries=['first','second'].map(key=>({key,title:'<b>'+key+'</b>',site,posted,url:'https://openai.com/index/'+key}))
 showRss({entries,errors:{'Mistral AI':'HTTP 503'},period:'前日8時から'})
 assert.match(elements.modal.innerHTML,/Mistral AIは未確認.*HTTP 503/)
 assert.match(elements.modal.innerHTML,/&lt;b&gt;first&lt;\/b&gt;/)
 assert.doesNotMatch(elements.modal.innerHTML,/ checked/)
 elements['rss-list']={querySelectorAll:()=>[]}
 await assert.rejects(action('rss-review'),/選んで/)
 elements['rss-list'].querySelectorAll=()=>[{value:'1'}]
 await action('rss-review')
 assert.match(elements.modal.innerHTML,/Claude.*second.*確認して取得・要約/)
 assert.doesNotMatch(elements.modal.innerHTML,/first/)
 await action('rss-list')
 assert.match(elements.modal.innerHTML,/value="1" checked/)
 assert.doesNotMatch(elements.modal.innerHTML,/value="0" checked/)
 assert.deepEqual(calls,[])
})

test('重要記事の上限に達しても、少数分野と公式発表から元記事を開ける',()=>{
 const ui=feed([
  ...Array.from({length:9},(_,i)=>({key:'code'+i,title:'Python '+i})),
  {key:'audio',title:'読み上げの検証',summary:'TTSと辞書を比較'},
  {key:'visual',title:'画像生成と動画生成',summary:'<b>公開要約</b>'},
  {key:'news',s:'OpenAI',title:'新機能の発表'}
 ])
 const articles=ui.state.items
 const sections=new Map(ui.digestSections(articles))
 assert.equal(sections.get('重要記事').length,5)
 assert.equal(sections.get('AIコーディング・Python').length,3)
 assert.deepEqual(Array.from(sections.get('音声生成'),x=>x.key),['audio'])
 assert.deepEqual(Array.from(sections.get('画像・動画生成'),x=>x.key),['visual'])
 assert.deepEqual(Array.from(sections.get('公式発表'),x=>x.key),['news'])
 ui.setArchive({records:{[ui.today+'/posted/all']:{summary:'<script>概要</script>',keys:articles.map(x=>x.key)}}})
 ui.render()
 const html=ui.elements.digest.innerHTML
 assert.match(html,/href="https:\/\/example.invalid\/audio"/)
 assert.match(html,/&lt;script&gt;概要/)
 assert.match(html,/&lt;b&gt;公開要約/)
 assert.doesNotMatch(html,/<script>/)
 assert.deepEqual(ui.calls,[])
})

test('作成済みの出典に追加記事を混ぜず、範囲ごとに結果を分ける',()=>{
 const ui=feed([{key:'first',publicSummary:true},{key:'more',publicSummary:true}])
 ui.setArchive({records:{[ui.today+'/posted/public']:{summary:'前回の要点',keys:['first']}}})
 ui.render()
 const html=ui.elements.digest.innerHTML
 assert.match(html,/追加あり 1件/)
 assert.match(html,/前回の要点/)
 assert.doesNotMatch(html,/example.invalid\/more|音声生成|公式発表/)
 assert.equal(ui.savedDigest('all',ui.state.items),'')
 assert.deepEqual(ui.calls,[])
})
