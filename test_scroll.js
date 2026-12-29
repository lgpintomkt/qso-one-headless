// Run with node test_scroll.js. Exercise the console's actual input handlers.
const assert = require('node:assert/strict');
const html = require('node:fs').readFileSync(__dirname + '/console.html','utf8');
const script = html.split('<script>')[1].split('</script>')[0];
const elements = {live:{
  addEventListener(name,fn){this[name]=fn},
  getBoundingClientRect(){return {top:0,left:0,width:360,height:674}},
  setPointerCapture(){}
}};
const calls=[];
let now=0;
const context={window:{},
 document:{getElementById:id=>elements[id]??={}},
 history:{replaceState(){}},location:{hash:''},sessionStorage:{},
 performance:{now:()=>now},calls
};
require('node:vm').runInNewContext(script.replace(/poll\(\);\s*$/, `
 frame='7'; act=data=>calls.push(data);
`),context);
const img=elements.live;
elements.down.onclick();
elements.up.onclick();
assert.equal(calls.length,2);
assert(calls[0].v>calls[0].endV && calls[1].v<calls[1].endV);
const wheel=deltaY=>img.wheel({deltaY,deltaX:0,deltaMode:0,preventDefault(){}});
wheel(5);wheel(8);wheel(45);
assert.equal(calls.length,3);
now=300;wheel(-30);
assert.equal(calls.length,4);
assert(calls[2].v>calls[2].endV && calls[3].v<calls[3].endV);
const event=y=>({clientX:140,clientY:y,isPrimary:true,button:0,pointerId:1});
img.onpointerdown(event(500));img.onpointerup(event(493));
img.onpointerdown(event(500));img.onpointermove(event(430));img.onpointerup(event(500));
img.onpointerdown(event(500));img.onpointercancel(event(500));img.onpointerup(event(500));
assert.equal(calls.length,4);
img.onpointerdown(event(500));img.onpointerup(event(200));
assert.equal(calls.length,5);
assert(calls.every(c=>c.action==='swipe'));
img.onpointerdown(event(420));img.onpointerup(event(420));
assert.equal(calls[5].action,'tap');
console.log('Scroll, momentum, drag cancellation and tap checks passed');

// Run the actual Relay playback code against a simulated browser audio graph.
async function testListen(){
 const frames=[];
 class AudioContext {
  state='running'; currentTime=0;
  async resume(){}
  async close(){this.state='closed'}
  createGain(){return {connect(){},disconnect(){}}}
  createBuffer(channels,length,hz){
   assert.deepEqual([channels,length,hz],[1,320,8000]);
   const samples=new Float32Array(length);
   frames.push(samples);
   return {getChannelData:()=>samples};
  }
  createBufferSource(){return {connect(){},start(){}}}
 }
 const vm=require('node:vm');
 vm.runInNewContext(require('node:fs').readFileSync(__dirname+'/worker/codec.js','utf8'),context);
 let abort;
 const chunks=[new Uint8Array(13),new Uint8Array(307+320).fill(127,307)];
 Object.assign(context,{AudioContext,AbortController,fetch:async(url,{signal})=>{
  assert.equal(url,'/rx');
  return {ok:true,body:{getReader:()=>({read:async()=>{
   if(chunks.length)return {value:chunks.shift()};
   return new Promise(resolve=>{abort=signal;signal.onabort=()=>resolve({done:true})});
  }})}};
 }});
 for(const stop of [elements.listen.onclick,context.window.onpagehide]){
  const listening=elements.listen.onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(frames.length,2);
  assert(frames[0].every(x=>x===0)&&frames[1].every(x=>x===1));
  assert(!abort.aborted);
  stop();
  await listening;
  assert(abort.aborted);
  assert.equal(elements.listen.textContent,'Listen');
 }
 console.log('Relay packet framing, playback, mute and page exit checks passed');
}
testListen().then(testPress).then(testMicGuard).then(testRecording).catch(error=>{console.error(error);process.exitCode=1});

function testPress(){
 const vm=require('node:vm');
 const hold=elements.hold;
 hold.setPointerCapture=()=>{};
 for(const event of ['onpointerup','onpointercancel','onlostpointercapture','blur','hidden']){
  const sent=[];
  let stopped=false;
  Object.assign(context,{setTimeout:()=>{},fake:{ready:'nonce',ws:{readyState:1,send:v=>sent.push(v)},
   stream:{getTracks:()=>[{stop(){stopped=true}}]}}});
  vm.runInNewContext('tx=fake',context);
  hold.onpointerdown({isPrimary:true,button:0,pointerId:8,preventDefault(){}});
  hold.onpointerup({pointerId:7});
  assert.deepEqual(sent,['{"down":"nonce"}']);
  if(event==='blur')context.window.onblur();
  else if(event==='hidden'){context.document.hidden=true;context.document.onvisibilitychange()}
  else hold[event]({pointerId:8});
  hold.onlostpointercapture({pointerId:8});
  assert.deepEqual(sent,['{"down":"nonce"}','up']);
  assert(stopped&&hold.disabled);
 }
 console.log('PTT pointer, blur and visibility release checks passed');
}

async function testMicGuard(){
 let mic=0,state={screen:'welcome'};
 context.AudioContext=class{
  audioWorklet={addModule:async()=>{}};
  async resume(){}
  async close(){}
 };
 context.fetch=async()=>({ok:true,json:async()=>state});
 context.navigator={mediaDevices:{async getUserMedia(){mic++;throw Error('test denial')}}};
 elements.tg.value='268401';
 await elements.prepare.onclick();
 assert.equal(mic,0);
 state={screen:'dmr_connected',talkgroup:9,call_type:'group',provider_status:'on',server:'brandmeister'};
 await elements.prepare.onclick();
 assert.equal(mic,0);
 state.talkgroup=268401;
 await elements.prepare.onclick();
 assert.equal(mic,1);
 console.log('Microphone preflight checks passed');
}

async function testRecording(){
 let upload,copy,pipe,stopped=false;
 const track={stop(){stopped=true}};
 context.clearTimeout=()=>{};
 context.navigator.mediaDevices.getUserMedia=async()=>({getAudioTracks:()=>[track],getTracks:()=>[track]});
 context.window.voicePipe=(_ctx,_dest,socket)=>{pipe=socket;return {capture(){},close(){}}};
 context.fetch=async(path,options)=>{
  if(path==='/screen')return {ok:true,json:async()=>({application:'qso_one',screen:'microphone_setup'})};
  assert.equal(path,'/mic-test');
  assert(stopped);
  upload=options.body;
  copy=upload.slice();
  return {ok:true,json:async()=>({result:'testing'})};
 };
 await elements.record.onclick();
 for(let n=0;n<100;n++)pipe.send(new Uint8Array(320).buffer);
 for(let n=0;n<999;n++)pipe.send(new Uint8Array(320).fill(60).buffer);
 assert(!upload);
 pipe.send(new Uint8Array(320).fill(60).buffer);
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(copy.length,320000);
 assert(copy.every(v=>v===60));
 assert(upload.every(v=>v===0));
 assert.match(elements.micStatus.textContent,/incomplete/);
 console.log('40-second capture, microphone shutoff and buffer clearing passed');
}
