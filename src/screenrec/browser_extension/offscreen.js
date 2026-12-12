const msg = (key, fallback) => chrome.i18n.getMessage(key) || fallback;
// A poll answers in microseconds and must not stall the timer, an upload moves many
// megabytes across a busy disk, and a control request closes a file. One timeout for
// all three meant the cheap requests were patient and the expensive ones gave up.
const POLL_TIMEOUT = 8000, UPLOAD_TIMEOUT = 90000, CONTROL_TIMEOUT = 20000;
const CAPS = ["split", "resume"];
let active = false, finishing = false, rotating = false, splitWanted = false, warned = false;
let recorder, stream, timer, upload = Promise.resolve(), queued = 0, sequence = 0, chunk = 1;
let base, token, fps = 30, policy = {}, failed = null, cancelled = false;

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

class BridgeError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

async function send(path, body, type, headers, timeout) {
  const response = await fetch(base + path, {method: body === undefined ? "GET" : "POST",
    headers:{"X-ScreenRec-Token":token, "Content-Type":type, ...headers}, body,
    signal:AbortSignal.timeout(timeout)});
  if (!response.ok) {
    let detail = "";
    try { detail = (await response.json()).error || ""; } catch (_) {}
    throw new BridgeError(detail || msg("bridgeError", "ScreenRec connection error: ") + response.status,
                          response.status);
  }
  return response.json();
}

// The bridge is on this machine, so a failed request is nearly always the browser or
// the disk pausing for a moment rather than the application dying. Ending the session
// on the first error is what used to break a healthy recording at a chunk boundary.
// Retries stay inside the window the application allows and stop at a refusal, which
// repeats the mistake no amount of waiting can fix.
async function attempt(path, body, type, headers, timeout) {
  const until = Date.now() + (policy.retry || 45) * 1000;
  let pause = 250;
  for (;;) {
    try {
      return await send(path, body, type, headers, timeout);
    } catch (error) {
      const refused = error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429;
      if (cancelled || refused || Date.now() + pause > until) throw error;
      console.warn("ScreenRec: retrying " + path + " (" + error.message + ")");
      await sleep(pause);
      pause = Math.min(pause * 2, 4000);
    }
  }
}

async function uploadChunk(part, number) {
  const size = part.size, piece = policy.part || 8 * 1024 * 1024;
  for (let offset = 0; offset < size; offset += piece) {
    const reply = await attempt("/chunk?seq=" + number + "&part=" + offset,
      part.slice(offset, Math.min(offset + piece, size)), "application/octet-stream",
      {"X-Chunk-Size": String(size), "X-Queued": String(queued)}, UPLOAD_TIMEOUT);
    // Commands ride along on the data path: a throttled timer must not be the only way
    // the extension learns that the recording ended or a chunk is due.
    if (reply.stop) stop();
    else if (reply.split) splitWanted = true;
  }
}

// A deep queue is normal on a weak machine, so crossing the soft limit is a log line;
// only a queue large enough to matter to the browser's own memory ends the session.
function checkQueue() {
  const soft = policy.queue || 32 * 1024 * 1024, hard = policy.hardQueue || 384 * 1024 * 1024;
  if (queued > hard) {
    failed = msg("uploadBehind", "Video transfer is falling behind. Reduce quality.");
    stop();
    return;
  }
  if (queued > soft) {
    if (!warned) console.warn("ScreenRec: " + queued + " bytes waiting for the application");
    warned = true;
  } else if (queued < soft / 2) warned = false;
}

function openRecorder() {
  const codecs = policy.codecs || ["vp9", "vp8"];
  const mimeType = codecs.map(codec => "video/webm;codecs=" + codec)
                         .find(type => MediaRecorder.isTypeSupported(type));
  if (!mimeType) throw new Error(msg("webmUnsupported", "The browser does not support WebM recording"));
  const next = new MediaRecorder(stream, {mimeType, videoBitsPerSecond: policy.bitrate || 12000000});
  next.ondataavailable = event => {
    if (!event.data.size || failed) return;
    const part = event.data, number = sequence++;
    queued += part.size;
    upload = upload.then(() => uploadChunk(part, number))
      .finally(() => { queued -= part.size; })
      .catch(error => { failed = error.message; stop(); });
  };
  next.onstop = () => { if (!rotating) finish(); };
  next.onerror = event => { failed = event.error?.message || msg("encoderError", "Browser encoder error"); stop(); };
  recorder = next;
  recorder.start(1000);
}

function acquire(streamId) {
  return navigator.mediaDevices.getUserMedia({audio:false,
    video:{mandatory:{chromeMediaSource:"tab", chromeMediaSourceId:streamId, maxFrameRate:fps}}});
}

function watch() {
  const track = stream.getVideoTracks()[0];
  if (track) track.onended = () => { if (active && !cancelled) recover(); };
}

function stop() {
  cancelled = true;
  clearInterval(timer);
  if (recorder && recorder.state !== "inactive") recorder.stop();
  else if (stream) stream.getTracks().forEach(track => track.stop());
}

async function finish() {
  if (finishing) return;
  finishing = true;
  clearInterval(timer);
  try {
    await upload;
    if (failed) {
      await attempt("/abort", JSON.stringify({error:failed}), "application/json", {}, CONTROL_TIMEOUT);
    } else {
      try {
        await attempt("/end", "{}", "application/json", {}, CONTROL_TIMEOUT);
      } catch (error) {
        // The application refused the tail of the stream; say so explicitly instead of
        // leaving it waiting for an end that will never arrive, so it can still publish
        // the chunks that were delivered whole.
        await attempt("/abort", JSON.stringify({error:msg("tabIncomplete",
          "The tab stream ended before the last chunk was delivered")}), "application/json", {}, CONTROL_TIMEOUT);
      }
    }
  } catch(error) {
    console.error("ScreenRec", error);
  } finally {
    active = false;
    stream?.getTracks().forEach(track => track.stop());
    chrome.runtime.sendMessage({target:"background", type:"finished"}).catch(() => {});
  }
}

// Only the encoder turns over here: the media stream, the port and the token all stay,
// which is the whole reason a chunk boundary no longer looks like a lost connection.
async function rotate() {
  if (rotating || failed || cancelled || !active) return;
  rotating = true;
  try {
    if (recorder && recorder.state !== "inactive") recorder.stop();
    await upload;
    if (failed || cancelled) return;
    splitWanted = false;
    const reply = await attempt("/split", "{}", "application/json", {}, CONTROL_TIMEOUT);
    sequence = 0;
    chunk = reply.chunk || chunk + 1;
    openRecorder();
  } catch (error) {
    if (!cancelled) { failed = error.message; stop(); }
  } finally {
    rotating = false;
    if (cancelled && active) finish();
  }
}

// The user can stop sharing, or the browser can retire the track, hours into a recording
// that is supposed to run until it is stopped. The chunk that holds real footage is
// closed and the tab is captured again instead of the session ending.
async function recover() {
  if (rotating || failed || cancelled || !active) return;
  rotating = true;
  try {
    const reply = await chrome.runtime.sendMessage({target:"background", type:"streamId"});
    if (!reply?.streamId) throw new Error(reply?.error || msg("tabEnded", "The browser stopped sharing this tab"));
    if (recorder && recorder.state !== "inactive") recorder.stop();
    await upload;
    if (failed || cancelled) return;
    const split = await attempt("/split", "{}", "application/json", {}, CONTROL_TIMEOUT);
    stream = await acquire(reply.streamId);
    watch();
    sequence = 0;
    chunk = split.chunk || chunk + 1;
    openRecorder();
    console.info("ScreenRec: tab capture resumed in chunk " + chunk);
  } catch (error) {
    if (!cancelled) { failed = error.message; stop(); }
  } finally {
    rotating = false;
    if (cancelled && active) finish();
  }
}

function poll() {
  let busy = false;
  return setInterval(async () => {
    if (busy || finishing || rotating) return;
    busy = true;
    try {
      const config = await attempt("/config", undefined, "application/json", {}, POLL_TIMEOUT);
      policy = config.tab || policy;
      if (config.split) splitWanted = true;
      if (config.stop) { stop(); return; }
      if (splitWanted) await rotate();
      checkQueue();
    } catch(error) {
      failed = error.message;
      stop();
    } finally {
      busy = false;
    }
  }, 500);
}

async function start(message) {
  if (active) throw new Error(msg("alreadyRecording", "Recording is already active"));
  active = true;
  cancelled = false; finishing = false; rotating = false; splitWanted = false; warned = false;
  base = message.base; token = message.token;
  failed = null; queued = 0; sequence = 0; chunk = 1; upload = Promise.resolve();
  stream = null; recorder = null;
  fps = message.config.fps || 30;
  policy = message.config.tab || {};
  try {
    stream = await acquire(message.streamId);
    if (cancelled) throw new Error(msg("popupNoActive", "No active recording"));
    watch();
    await attempt("/begin", JSON.stringify({title:message.title, caps:CAPS,
                                            version:chrome.runtime.getManifest().version}),
                  "application/json", {}, CONTROL_TIMEOUT);
    if (cancelled) throw new Error(msg("popupNoActive", "No active recording"));
    openRecorder();
    timer = poll();
  } catch(error) {
    active = false;
    stream?.getTracks().forEach(track => track.stop());
    try { await send("/abort", JSON.stringify({error:error.message}), "application/json", {}, CONTROL_TIMEOUT); } catch (_) {}
    throw error;
  }
}

chrome.runtime.onMessage.addListener((message,sender,respond) => {
  if (message.target !== "offscreen") return;
  if (message.type === "state") { respond({active, chunk, behind:warned, error:failed}); return; }
  if (message.type === "stop") { stop(); respond({ok:active}); return; }
  if (message.type === "start") {
    start(message).then(() => respond({ok:true}), error => respond({ok:false,error:error.message}));
    return true;
  }
});
