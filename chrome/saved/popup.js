'use strict'
const $=id=>document.getElementById(id)
const home='http://127.0.0.1:8765/'
const qiita='https://qiita.com'
const zenn='https://zenn.dev'
const xSites=['https://x.com','https://twitter.com','https://www.x.com','https://www.twitter.com']
const limit=100

// Runs only on a user-selected tab. Do not copy the page HTML, profile or cookies.
function pageLinks(origin,isX){
 if(location.origin!==origin)return []
 const rows=[]
 const root=document.querySelector('main,[role="main"]')||document.body
 for(const a of root.querySelectorAll('a[href]')){
  if(!(a instanceof HTMLAnchorElement)||!a.getClientRects().length||a.closest('nav,aside,footer'))continue
  if(isX){
   if(a.pathname.includes('/status/'))rows.push({url:a.href})
   continue
  }
  const title=(a.querySelector('h1,h2,h3,h4')||a).innerText?.trim()
  if(title)rows.push({url:a.href,title:title.slice(0,500)})
 }
 return rows
}

function linkKey(url){
 const u=new URL(url)
 if(u.origin===qiita)return 'Qiita/'+u.pathname.split('/').at(-1)
 if(u.origin===zenn)return url
 return 'X/'+u.pathname.split('/').at(-1)
}

function candidates(rows,origin){
 const isX=xSites.includes(origin)
 const path=origin===qiita?/^\/[\w-]+\/items\/[\w-]+\/?$/:/^\/[\w-]+\/(?:articles|scraps|books)\/[\w-]+\/?$/
 const links=new Map()
 for(const row of rows){
  if(typeof row?.url!=='string')continue
  let u
  try{u=new URL(row.url)}catch{continue}
  if(u.username||u.password||u.pathname.length>1024)continue
  let url,title
  if(isX){
   const post=u.pathname.match(/^\/(\w+|i\/web)\/status\/([1-9]\d{0,19})(?:\/(?:photo|video)\/\d+)?\/?$/)
   if(!xSites.includes(u.origin)||!post)continue
   url='https://x.com/'+post[1]+'/status/'+post[2]
   title='Xの投稿 '+post[2]
  }else{
   if(u.origin!==origin||!path.test(u.pathname)||typeof row.title!=='string')continue
   title=row.title.replace(/\s+/g,' ').trim().slice(0,500)
   if(!title)continue
   url=origin+u.pathname.replace(/\/$/,'')
  }
  const key=linkKey(url)
  if(!links.has(key))links.set(key,[url,title])
 }
 return [...links.values()]
}

async function getQiita(path,token){
 let response
 try{
  response=await fetch(qiita+'/api/v2/'+path,{
   credentials:'omit',redirect:'error',cache:'no-store',referrerPolicy:'no-referrer',
   headers:{Authorization:'Bearer '+token},signal:AbortSignal.timeout(15000)
  })
 }catch{throw Error('Qiitaに接続できません。通信状態と拡張機能の権限を確認してください。')}
 if(response.status===429)throw Error('Qiitaの取得上限に達しました。時間をおいてやり直してください。')
 if(!response.ok)throw Error('Qiitaから取得できません（HTTP '+response.status+'）。トークンと読取権限を確認してください。')
 try{return await response.json()}catch{throw Error('Qiitaの応答形式を確認できません。')}
}

async function stocks(){
 const token=$('token').value.trim(),page=$('page').valueAsNumber
 $('token').value=''
 if(!token||!Number.isInteger(page)||page<1||page>100)throw Error('読取用トークンと1〜100のページ番号を入力してください。')
 if(!await chrome.permissions.request({origins:[qiita+'/*']}))throw Error('公式APIを使うにはQiitaへのアクセス許可が必要です。')
 const user=await getQiita('authenticated_user',token)
 if(typeof user?.id!=='string'||!/^[-\w]+$/.test(user.id))throw Error('Qiitaのユーザーを確認できません。')
 const rows=await getQiita('users/'+user.id+'/stocks?page='+page+'&per_page=100',token)
 if(!Array.isArray(rows))throw Error('ストック一覧を確認できません。')
 return rows
}

async function showInDigest(site,kind,links){
 // Open a fresh tab to avoid replacing any existing draft.
 const tab=await chrome.tabs.create({url:home,active:false})
 for(let i=0;i<50;i++){
  await new Promise(resolve=>setTimeout(resolve,200))
  const current=await chrome.tabs.get(tab.id)
  if(current.status!=='complete')continue
  if(current.url!==home)break
  const [page]=await chrome.scripting.executeScript({
   target:{tabId:tab.id},world:'MAIN',
   func:()=>document.documentElement.dataset.mode==='live'&&typeof window.receiveSavedArticles==='function'
  })
  if(!page?.result)continue
  // Bind delivery to the document that answered, even if the tab navigates.
  const [delivery]=await chrome.scripting.executeScript({
   target:{tabId:tab.id,documentIds:[page.documentId]},world:'MAIN',
   func:(address,site,kind,links)=>location.href===address&&window.receiveSavedArticles(site,kind,links),
   args:[home,site,kind,links]
  })
  if(!delivery?.result)break
  await chrome.tabs.update(tab.id,{active:true})
  return
 }
 throw Error('本人用画面に渡せません。Tech Digestの起動とポート8765を確認してください。')
}

let list=[]
function entry(url,title,kind){
 const item=document.createElement('div')
 item.className='entry'
 item.title=title+'\n'+url
 const label=document.createElement('span'),meta=document.createElement('span')
 label.textContent=title
 meta.className='meta'
 meta.textContent=(kind?kind+' · ':'')+url.slice(8)
 item.append(label,meta)
 return item
}
function renderList(rows){
 list=rows
 $('manual').hidden=true
 $('manual').value=''
 $('count').textContent=rows.length+' / '+limit
 $('clear').hidden=!rows.length
 $('empty').hidden=rows.length>0
 $('copy').disabled=!rows.length
 $('copy').textContent=rows.length?rows.length+'件をTech Digest用にコピー':'Tech Digest用にコピー'
 $('list').replaceChildren()
 for(const {url,title,kind} of rows){
  const row=document.createElement('div'),remove=document.createElement('button')
  row.className='row'
  remove.className='plain'
  remove.textContent='外す'
  remove.setAttribute('aria-label',title+'の'+kind+'を外す')
  remove.onclick=()=>updateList(items=>items.filter(x=>x.url!==url||x.kind!==kind))
  row.append(entry(url,title,kind),remove)
  $('list').append(row)
 }
}
async function updateList(change){
 try{
  await navigator.locks.request('digest-links',async()=>{
   const {links=[]}=await chrome.storage.session.get('links')
   const next=change(links)
   if(next.length>limit)throw Error('リストの空きは'+(limit-links.length)+'件です。選択を減らすか、先にコピーしてください。')
   await chrome.storage.session.set({links:next})
   renderList(next)
   const added=next.length-links.length
   $('status').textContent=added>0?added+'件追加しました。':added===0?'すでにリストにあります。':'リストから外しました。'
  })
 }catch(error){
  $('status').textContent='リストを変更できません。'+error.message
 }
}
function addLinks(links){
 const kind=$('kind').value
 return updateList(items=>{
  const known=new Set(items.filter(item=>item.kind===kind).map(item=>linkKey(item.url)))
  const fresh=links.filter(([url])=>!known.has(linkKey(url)))
  return items.concat(fresh.map(([url,title])=>({url,title,kind})))
 })
}
function choose(links){
 const choices=$('choices')
 choices.replaceChildren()
 $('picker').hidden=false
 const boxes=links.map(([url,title])=>{
  const row=document.createElement('label'),box=document.createElement('input')
  row.className='row'
  box.type='checkbox'
  row.append(box,entry(url,title))
  choices.append(row)
  return box
 })
 function selected(){return links.filter((_,i)=>boxes[i].checked)}
 function refresh(){
  const count=selected().length
  $('selected').textContent=count+' / '+links.length+'件を選択'
  $('toggle').textContent=count?'選択を解除':'すべて選択'
  $('add').disabled=!count
 }
 choices.onchange=refresh
 $('toggle').onclick=()=>{
  const checked=!selected().length
  for(const box of boxes)box.checked=checked
  refresh()
 }
 $('add').onclick=()=>addLinks(selected())
 refresh()
}
async function copyList(){
 const text=['Tech Digestリンク一覧',...list.map(x=>[x.url,x.kind,x.title].join('\t'))].join('\n')
 try{
  await navigator.clipboard.writeText(text)
  $('status').textContent='コピーしました。Tech Digestの貼り付け欄でCtrl+Vを押してください。'
 }catch{
  $('manual').hidden=false
  $('manual').value=text
  $('manual').select()
  $('status').textContent='自動でコピーできません。選択したリストをCtrl+Cでコピーしてください。'
 }
}
async function start(){
 const {links=[]}=await chrome.storage.session.get('links')
 renderList(links)
 $('copy').onclick=copyList
 $('clear').onclick=()=>{
  if(confirm('コピー用リストを空にしますか？Tech Digestに保存した記事は残ります。'))updateList(()=>[])
 }
 const [tab]=await chrome.tabs.query({active:true,currentWindow:true})
 const origin=tab?.url&&new URL(tab.url).origin
 const isX=xSites.includes(origin)
 if(origin!==zenn&&origin!==qiita&&!isX){
  $('status').textContent='リンクの追加はX・Qiita・Zennのタブで行えます。'
  return
 }
 const site=isX?'X':origin===zenn?'Zenn':'Qiita'
 $('heading').textContent=site+'から追加'
 $('source').hidden=false
 $('api').hidden=origin!==qiita
 $('direct').hidden=isX
 $('status').textContent=''
 const kinds=isX?['ブックマーク','いいね','ホーム','リスト']:origin===zenn?['ブックマーク','いいね']:['ストック']
 for(const kind of kinds)$('kind').add(new Option(kind,kind))
 const current=candidates([{url:tab.url,title:tab.title||tab.url.split(/[?#]/)[0]}],origin)
 if(current.length){
  $('current').hidden=false
  $('current').onclick=()=>addLinks(current)
  $('extract').className='secondary'
 }
 async function run(mode){
  const buttons=[$('extract'),$('stocks'),$('direct'),$('kind'),$('current')]
  for(const b of buttons)b.disabled=true
  $('status').textContent='候補を確認中…'
  $('picker').hidden=true
  try{
   let rows
   if(mode==='api')rows=await stocks()
   else{
    try{
     const [page]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:pageLinks,args:[origin,isX]})
     rows=page?.result||[]
    }catch{
     throw Error('タブを読み取れません。ページを開き直してから拡張機能を押してください。')
    }
   }
   const links=candidates(rows,origin)
   if(!links.length)throw Error('対象のリンクが見つかりません。記事や投稿を開いてください。')
   if(mode==='choose'){
    choose(links)
    $('status').textContent=isX?'Xは投稿URLだけを集めます。本文は貼り付け後に入力できます。':''
    return
   }
   if(links.length>limit)throw Error('候補が100件を超えました。「一覧から選ぶ」で絞り込んでください。')
   $('status').textContent=links.length+'件を本人用画面に渡しています…'
   try{
    await showInDigest(site,$('kind').value,links)
   }catch{
    $('status').textContent='本人用画面に渡せません。Tech Digestの起動とポート8765を確認してください。'
   }
  }catch(error){
   $('status').textContent=error.message
  }finally{
   for(const b of buttons)b.disabled=false
  }
 }
 $('extract').onclick=()=>run('choose')
 $('direct').onclick=()=>run('direct')
 $('stocks').onclick=()=>run('api')
}
start().catch(()=>{$('status').textContent='リストかタブを読み込めません。拡張を開き直してください。'})
