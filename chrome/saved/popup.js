'use strict'
const $=id=>document.getElementById(id)
const home='http://127.0.0.1:8765/'
const qiita='https://qiita.com'
const zenn='https://zenn.dev'

// Runs only on a user-selected tab. Do not copy the page HTML, profile or cookies.
function titles(origin){
 if(location.origin!==origin)return []
 const rows=[]
 const root=document.querySelector('main,[role="main"]')||document.body
 for(const a of root.querySelectorAll('a[href]')){
  if(!a.getClientRects().length||a.closest('nav,aside,footer'))continue
  const title=(a.querySelector('h1,h2,h3,h4')||a).innerText?.trim()
  if(title)rows.push({url:a.href,title:title.slice(0,500)})
 }
 return rows
}

function candidates(rows,origin){
 const path=origin===qiita?/^\/[\w-]+\/items\/[\w-]+\/?$/:/^\/[\w-]+\/(?:articles|scraps|books)\/[\w-]+\/?$/
 const links=new Map()
 for(const row of rows){
  if(typeof row?.url!=='string'||typeof row.title!=='string'||!row.title.trim())continue
  let u
  try{u=new URL(row.url)}catch{continue}
  if(u.origin!==origin||u.username||u.password||!path.test(u.pathname))continue
  const url=origin+u.pathname.replace(/\/$/,'')
  if(!links.has(url))links.set(url,row.title.trim().slice(0,500))
 }
 return [...links]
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

async function start(){
 const [tab]=await chrome.tabs.query({active:true,currentWindow:true})
 const origin=tab?.url&&new URL(tab.url).origin
 if(origin!==zenn&&origin!==qiita){
  $('status').textContent='ZennのライブラリかQiitaのストック一覧を開き、もう一度拡張機能を押してください。'
  return
 }
 const site=origin===zenn?'Zenn':'Qiita'
 $('heading').textContent=site+'から取り込む'
 $('source').hidden=false
 $('api').hidden=origin!==qiita
 for(const kind of origin===zenn?['ブックマーク','いいね']:['ストック'])$('kind').add(new Option(kind,kind))
 $('status').textContent=''
 async function run(useApi){
  $('extract').disabled=$('stocks').disabled=$('kind').disabled=true
  $('status').textContent='候補を確認中…'
  try{
   let rows
   if(useApi)rows=await stocks()
   else{
    try{
     const [page]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:titles,args:[origin]})
     rows=page?.result||[]
    }catch{
     throw Error('保存一覧を読み取れません。タブを開き直して拡張機能を押してください。')
    }
   }
   const links=candidates(rows,origin)
   if(!links.length)throw Error(useApi?'このページには記事がありません。':'記事が見つかりません。保存一覧を開くか、手動の貼り付けをお試しください。')
   if(links.length>100)throw Error('候補が100件を超えました。範囲を選んで手動で貼り付けてください。')
   $('status').textContent=links.length+'件を本人用画面に渡しています…'
   try{
    await showInDigest(site,$('kind').value,links)
   }catch{
    $('status').textContent='本人用画面に渡せません。WSLでTech Digestを起動し、127.0.0.1:8765を開けることを確認してください。'
   }
  }catch(error){
   $('status').textContent=error.message
  }finally{
   $('extract').disabled=$('stocks').disabled=$('kind').disabled=false
  }
 }
 $('extract').onclick=()=>run(false)
 $('stocks').onclick=()=>run(true)
}
start().catch(()=>{$('status').textContent='タブを確認できません。保存一覧を開き直してください。'})
