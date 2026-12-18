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
 elements.context.querySelector=()=>({getContext(){},isConnected:false})
 const document={
  documentElement:{dataset:{mode:'demo'}},getElementById:id=>elements[id],
  querySelectorAll:()=>[],addEventListener(){}
 }
 const calls=[]
 const app=runInNewContext(script+`
  save=()=>calls.push('save')
  api=command=>calls.push(command)
  ;({state,today,shift,render,action,filterSites,askGroups,digestInput})
 `,{document,calls,window:{scrollTo(){}},matchMedia:()=>({matches:true})})
 app.state.items=items.map(({key,daysAgo=0,...fields})=>({
  key,title:'AI '+key,date:app.shift(app.today,-daysAgo),time:'09:00',s:'Zenn',
  url:'https://example.invalid/'+key,text:'本文',summary:'要約',tags:['活用事例'],
  saved:[],history:[],...fields
 }))
 app.render()
 const checkbox=elements['excerpt-only']
 function toggle(){
  checkbox.checked=!checkbox.checked
  checkbox.onchange()
 }
 const site=name=>app.action('site-'+app.filterSites().indexOf(name))
 const cards=()=>Array.from(elements.list.innerHTML.matchAll(/data-key="([^"]+)"/g),m=>m[1])
 const picks=()=>Array.from(elements.digest.innerHTML.matchAll(/data-pick="([^"]+)"/g),m=>m[1])
 return {...app,elements,checkbox,toggle,site,cards,picks,calls}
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
