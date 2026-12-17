import { parseRange } from "@/lib/media-range";
import fs from "node:fs";
import path from "node:path";
import { Readable } from "node:stream";
import { voiceAttempt, voiceCaseDir, voiceReports } from "@/lib/cloud-voice-reports";

export const dynamic = "force-dynamic";
export async function GET(req:Request, ctx:{params:Promise<{id:string;attempt:string;file:string}>}) {
  const {id,attempt,file}=await ctx.params;
  const dir=voiceAttempt(id,attempt);
  if(!dir) return new Response(null,{status:404});
  const q=new URL(req.url).searchParams;
  let target:string;
  if(file==="microphone.wav" && q.get("case") && q.get("case")!.length<=250 && /^(?:|turn-\d+)$/.test(q.get("turn")||"")) {
    target=path.join(voiceCaseDir(dir,q.get("case")!),q.get("turn")||"","steps",file);
  } else if(file==="capture.mp4" && q.get("case") && q.get("case")!.length<=250 && !q.has("turn")) {
    target=path.join(voiceCaseDir(dir,q.get("case")!), file);
  } else if(Object.hasOwn(voiceReports,file)) {
    target=path.join(dir,"batch",voiceReports[file]);
  } else return new Response(null,{status:404});
  const stat=await fs.promises.stat(target).catch(()=>null);
  if(!stat?.isFile()) return new Response(null,{status:404});
  if (file === "capture.mp4" || file === "microphone.wav") {
    const requested = req.headers.get("range");
    const range = parseRange(requested, stat.size);
    const headers = new Headers({"Content-Type":file === "microphone.wav" ? "audio/wav" : "video/mp4","Cache-Control":"private, no-store",
      "X-Content-Type-Options":"nosniff","Accept-Ranges":"bytes"});
    if (requested && !range) {
      headers.set("Content-Range", "bytes */" + stat.size);
      return new Response(null,{status:416,headers});
    }
    if (range) headers.set("Content-Range", `bytes ${range.start}-${range.end}/${stat.size}`);
    headers.set("Content-Length",String(range ? range.end-range.start+1 : stat.size));
    const stream = fs.createReadStream(target,range || undefined);
    return new Response(Readable.toWeb(stream) as ReadableStream,{status:range ? 206 : 200,headers});
  }
  const html=file==="turns.html";
  return new Response(Readable.toWeb(fs.createReadStream(target)) as ReadableStream,{headers:{
    "Content-Type":html?"text/html; charset=utf-8":"text/csv; charset=utf-8",
    "Content-Length":String(stat.size),"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff",
    "Content-Disposition":(html?"inline":"attachment")+"; filename*=UTF-8''"+encodeURIComponent(file),
    "Content-Security-Policy":"sandbox allow-downloads; default-src 'none'; style-src 'unsafe-inline'",
  }});
}
