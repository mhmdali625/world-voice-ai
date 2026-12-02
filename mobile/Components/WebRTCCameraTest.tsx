
import { useEffect, useRef, useState } from 'react';

import {
  mediaDevices,
  MediaStream,
  RTCPeerConnection,
  RTCSessionDescription,
  RTCView,
} from 'react-native-webrtc';

import {
  AccessibilityInfo,
  AppState,
  Dimensions,
  Pressable,
  StyleSheet,
  Text,
  View,
} from 'react-native';

// The camera preview never shrinks below this (portrait-locked UI: the window height is fixed).
const MIN_PREVIEW_HEIGHT = Math.round(Dimensions.get('window').height * 0.22);

import { Accelerometer } from 'expo-sensors';

import { BACKEND_URL, authHeaders } from '../Services/config';
import { OrientationTracker } from '../Services/orientation';
import { AppLifecycle, RecoveryLock, decideStall, withTimeout, supervisorDelayMs } from '../Services/streamLifecycle';
import { diag } from '../Services/diagnostics';
import { getDeviceId } from '../Services/device';
import { announce, playEarcon } from '../Services/feedback';

import LiveAskPanel from './LiveAskPanel';

type Props = {
  onClose: () => void;
  /** Start the camera and streaming as soon as the screen opens. */
  autoStart?: boolean;
  /** Also listen hands-free (no button) once streaming is live. */
  autoHandsFree?: boolean;
};

// The phone streams to the BACKEND (backend/stream_service.py),
// which keeps useful frames for the assistant's memory and
// forwards the video to the dashboard. Signalling is one HTTP
// request (offer -> answer); the old WebSocket relay and its
// hardcoded IP are no longer needed.

// Phone and laptop are on the same LAN: no STUN server needed,
// which makes negotiation fast (measured 0.12 s vs ~10 s).
const PEER_CONFIG = { iceServers: [] };

const ICE_GATHER_TIMEOUT_MS = 2000;
const PUBLISH_TIMEOUT_MS = 15000;

const CAMERA_START_TIMEOUT_MS = 10000;

export default function WebRTCCameraTest({
  onClose,
  autoStart = false,
  autoHandsFree = false,
}: Props) {
  const streamRef = useRef<MediaStream | null>(null);
  const peerRef = useRef<RTCPeerConnection | null>(null);

  const mountedRef = useRef(true);
  const cameraRequestRef = useRef(0);

  // True when the user wants streaming to stay connected.
  const shouldConnectRef = useRef(false);

  // APK #6: what the USER wants (auto-start / Start Streaming = true, the user's
  // Stop / Back = false). shouldConnectRef is cleared by every internal restart;
  // using it as "the user wants streaming" lost the camera when the app was left
  // during a restart. The supervisor brings the camera back while this is true.
  const wantStreamRef = useRef(false);
  const startingRef = useRef(false);
  const supervisorFailuresRef = useRef(0);
  const lastSupervisorRestartRef = useRef(0);

  // Increases with every new publish attempt; stale attempts
  // compare against it and stop.
  const attemptRef = useRef(0);

  // Automatic reconnection state.
  const retryCountRef = useRef(0);

  const retryTimerRef = useRef<
    ReturnType<typeof setTimeout> | null
  >(null);

  const peerTimerRef = useRef<
    ReturnType<typeof setTimeout> | null
  >(null);

  const [streamUrl, setStreamUrl] = useState<string | null>(
    null
  );

  const [starting, setStarting] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [status, setStatus] = useState('Camera stopped');

  // True while the video connection to the backend is up.
  const [live, setLive] = useState(false);

  // Spoken connection status: once when connected, once per drop.
  const announcedLiveRef = useRef(false);

  // ==========================================
  // 1. STATUS
  // ==========================================

  function updateStatus(message: string) {
    console.log('[WebRTC]', message);

    if (mountedRef.current) {
      setStatus(message);
    }
  }

  // ==========================================
  // 2. TIMER CLEANUP
  // ==========================================

  function clearRetryTimer() {
    if (retryTimerRef.current !== null) {
      clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    }
  }

  function clearPeerTimer() {
    if (peerTimerRef.current !== null) {
      clearTimeout(peerTimerRef.current);
      peerTimerRef.current = null;
    }
  }

  // ==========================================
  // 3. CLOSE WEBRTC PEER (camera keeps running)
  // ==========================================

  function closePeer() {
    clearPeerTimer();

    const peer = peerRef.current;
    peerRef.current = null;

    if (peer) {
      peer.close();
    }
  }

  // ==========================================
  // 4. AUTOMATIC RECONNECTION
  // ==========================================

  function scheduleReconnect() {
    if (
      recoveryRef.current.running ||          // a full restart is already rebuilding the stream
      !mountedRef.current ||
      !shouldConnectRef.current ||
      !streamRef.current ||
      retryTimerRef.current !== null
    ) {
      return;
    }

    // Exponential backoff:
    // 1s, 2s, 4s, 8s, then maximum 10s.
    const delay = Math.min(
      1000 * Math.pow(
        2,
        Math.min(retryCountRef.current, 4)
      ),
      10000
    );

    retryCountRef.current += 1;

    updateStatus(
      `Connection lost - retrying in ${delay / 1000}s...`
    );

    retryTimerRef.current = setTimeout(() => {
      retryTimerRef.current = null;
      void publish();
    }, delay);
  }

  function recoverConnection() {
    if (!shouldConnectRef.current) {
      return;
    }

    closePeer();
    scheduleReconnect();
  }

  function watchPeer(
    peer: RTCPeerConnection,
    delay: number
  ) {
    clearPeerTimer();

    peerTimerRef.current = setTimeout(() => {
      peerTimerRef.current = null;

      if (
        shouldConnectRef.current &&
        peerRef.current === peer &&
        peer.connectionState !== 'connected'
      ) {
        updateStatus(
          'Video connection stalled - reconnecting...'
        );

        recoverConnection();
      }
    }, delay);
  }

  // ==========================================
  // 5. STOP EVERYTHING
  // ==========================================

  function stopEverything() {
    cameraRequestRef.current += 1;
    attemptRef.current += 1;

    // Disable automatic retries.
    shouldConnectRef.current = false;

    clearRetryTimer();
    closePeer();

    // Release the native camera.
    streamRef.current?.getTracks().forEach(track => {
      track.stop();
    });

    streamRef.current = null;

    if (mountedRef.current) {
      setStreamUrl(null);
      setStarting(false);
      setConnecting(false);
      setLive(false);

      updateStatus('Camera stopped');
    }
  }

  // ==========================================
  // 6. COMPONENT CLEANUP
  // ==========================================

  useEffect(() => {
    mountedRef.current = true;

    return () => {
      mountedRef.current = false;
      cameraRequestRef.current += 1;
      attemptRef.current += 1;
      shouldConnectRef.current = false;

      clearRetryTimer();
      closePeer();

      streamRef.current?.getTracks().forEach(track => {
        track.stop();
      });

      streamRef.current = null;
    };
  }, []);

  // ==========================================
  // 7. START ANDROID CAMERA
  // ==========================================

  async function startCamera(): Promise<boolean> {
    // A ref, not the `starting` state: callbacks created at the first render
    // (AppState, supervisor) would always see starting === false.
    if (startingRef.current || streamRef.current) {
      return Boolean(streamRef.current);
    }

    const requestId = ++cameraRequestRef.current;

    startingRef.current = true;
    setStarting(true);
    updateStatus('Starting Android camera...');
    diag('camera', 'start_camera', { app_state: AppState.currentState });

    try {
      // A camera request that never answers (app left while it ran) used to
      // hold the recovery lock forever: no automatic restart any more.
      const stream = await withTimeout(mediaDevices.getUserMedia({
        audio: false,
        video: {
          facingMode: 'environment',
          frameRate: 15,
        },
      }), CAMERA_START_TIMEOUT_MS, 'The camera');

      if (
        !mountedRef.current ||
        requestId !== cameraRequestRef.current
      ) {
        stream.getTracks().forEach(track => {
          track.stop();
        });

        return false;
      }

      streamRef.current = stream;

      setStreamUrl(stream.toURL());

      updateStatus(
        'Camera ready - start streaming'
      );
      diag('camera', 'camera_ready', {});
      return true;
    } catch (error) {
      cameraRequestRef.current += 1;            // a late answer is released, never used
      diag('camera', 'camera_error', { error: error instanceof Error ? error.message.slice(0, 100) : 'unknown' });
      updateStatus(
        error instanceof Error
          ? `Camera error: ${error.message}`
          : 'Camera could not start'
      );
      AccessibilityInfo.announceForAccessibility('The camera could not start.');
      return false;
    } finally {
      startingRef.current = false;
      if (mountedRef.current) {
        setStarting(false);
      }
    }
  }

  // ==========================================
  // 8. CREATE A WEBRTC PEER CONNECTION
  // ==========================================

  function createPeer(stream: MediaStream) {
    const pc = new RTCPeerConnection(PEER_CONFIG);

    peerRef.current = pc;

    // Send the camera track to the backend.
    stream.getTracks().forEach(track => {
      pc.addTrack(track, stream);
    });

    pc.addEventListener(
      'connectionstatechange',
      () => {
        if (peerRef.current !== pc) {
          return;
        }

        const state = pc.connectionState;

        console.log(
          '[WebRTC] Connection state:',
          state
        );
        diag('camera', 'peer_state', { state });

        if (mountedRef.current) {
          setLive(state === 'connected');
        }

        if (state === 'connected') {
          clearPeerTimer();
          retryCountRef.current = 0;
          if (!announcedLiveRef.current) {
            announcedLiveRef.current = true;
            void playEarcon('success');
            AccessibilityInfo.announceForAccessibility(
              'Assistant connected. You can ask your question.'
            );
          }

          updateStatus(
            'Connected - live video streaming!'
          );
        } else if (state === 'disconnected') {
          updateStatus(
            'Video interrupted - checking connection...'
          );

          // Give a temporary interruption time
          // to recover before restarting.
          watchPeer(pc, 6000);
        } else if (state === 'failed') {
          updateStatus(
            'Video connection failed - reconnecting...'
          );
          if (announcedLiveRef.current) {
            announcedLiveRef.current = false;
            void announce('connection_failed', 'error');
          }

          watchPeer(pc, 2000);
        }
      }
    );

    return pc;
  }

  // ==========================================
  // 9. WAIT FOR ICE GATHERING (non-trickle)
  // ==========================================

  function waitForIceGathering(pc: RTCPeerConnection) {
    if (pc.iceGatheringState === 'complete') {
      return Promise.resolve();
    }

    return new Promise<void>(resolve => {
      const timer = setTimeout(resolve, ICE_GATHER_TIMEOUT_MS);

      pc.addEventListener('icegatheringstatechange', () => {
        if (pc.iceGatheringState === 'complete') {
          clearTimeout(timer);
          resolve();
        }
      });
    });
  }

  // ==========================================
  // 10. PUBLISH THE CAMERA TO THE BACKEND
  // ==========================================

  async function publish() {
    const stream = streamRef.current;

    if (!shouldConnectRef.current || !stream) {
      return;
    }

    const attempt = ++attemptRef.current;

    closePeer();

    const pc = createPeer(stream);

    const controller = new AbortController();
    const timeout = setTimeout(
      () => controller.abort(),
      PUBLISH_TIMEOUT_MS
    );

    try {
      updateStatus('Connecting to the assistant server...');

      const offer = await pc.createOffer({});
      await pc.setLocalDescription(offer);
      await waitForIceGathering(pc);

      const local = pc.localDescription;

      if (
        attempt !== attemptRef.current ||
        peerRef.current !== pc ||
        !shouldConnectRef.current ||
        !local
      ) {
        return;
      }

      const response = await fetch(`${BACKEND_URL}/stream/publish`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...authHeaders(),
        },
        body: JSON.stringify({
          sdp: local.sdp,
          type: local.type,
          device_id: getDeviceId(),
        }),
        signal: controller.signal,
      });

      if (response.status === 401) {
        updateStatus('Access code missing or wrong - check Settings, then reopen the assistant');
        AccessibilityInfo.announceForAccessibility('The laptop needs the access code. Check the settings.');
        shouldConnectRef.current = false;        // retrying cannot help until the code is fixed
        setConnecting(false);
        return;
      }

      if (!response.ok) {
        throw new Error(`Server answered HTTP ${response.status}`);
      }

      const answer: { sdp: string; type: 'answer' } =
        await response.json();

      if (attempt !== attemptRef.current || peerRef.current !== pc) {
        return;
      }

      await pc.setRemoteDescription(
        new RTCSessionDescription(answer)
      );

      if (pc.connectionState !== 'connected') {
        updateStatus('Answer received - connecting video...');
      }

      // Recover automatically if the connection never comes up.
      watchPeer(pc, 15000);
    } catch (error) {
      if (attempt !== attemptRef.current) {
        return;
      }

      console.error('[WebRTC] Publish error:', error);
      // APK #6: "Fetch request has been canceled" = our own publish timeout fired; a
      // ConnectException / NoRouteToHost = the laptop was really unreachable on the network.
      diag('camera', 'publish_error', controller.signal.aborted
        ? { error: 'timeout: the laptop did not answer the video offer in time' }
        : { error: error instanceof Error ? error.message.slice(0, 100) : 'unknown' });

      updateStatus(
        'Could not reach the assistant server - retrying...'
      );

      recoverConnection();
    } finally {
      clearTimeout(timeout);
    }
  }

  // ==========================================
  // 11. CONNECT BUTTON
  // ==========================================

  function connectToDashboard() {
    wantStreamRef.current = true;
    if (!streamRef.current) {
      updateStatus('Start the camera first');
      return;
    }

    if (shouldConnectRef.current) {
      return;
    }

    shouldConnectRef.current = true;
    retryCountRef.current = 0;

    setConnecting(true);
    clearRetryTimer();

    void publish();
  }

  // ==========================================
  // 12. HANDS-FREE START (no tap needed)
  // ==========================================

  useEffect(() => {
    if (!autoStart) {
      return;
    }
    void (async () => {
      updateStatus('Starting the assistant...');
      if (await startCamera()) {
        connectToDashboard();
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ==========================================
  // 12b. LEAVING / REOPENING THE APP, FROZEN CAMERA
  // ==========================================
  //
  // Phone bug: after leaving and reopening the app the preview was black
  // or frozen. Android takes the camera away from a background app; the
  // old stream and peer kept "running" without pictures. Now the camera
  // and connection are released when the app goes to the background and
  // started again (same as the auto-start) when it comes back.

  // APK #3 loop fix: Android also reports "background" for SHORT pauses (its
  // permission activity, system overlays) - the old handler released the camera
  // at every hands-free re-arm. AppLifecycle (Services/streamLifecycle.ts) releases
  // only after a real background, and one RecoveryLock keeps AppState, the stall
  // watchdog and reconnection from closing each other's new stream.
  const recoveryRef = useRef(new RecoveryLock());

  async function restartStreaming(message: string) {
    diag('camera', 'restart_requested', { reason: message, busy: recoveryRef.current.running });
    await recoveryRef.current.runOrQueue(async () => {
      if (!wantStreamRef.current) return;       // the user stopped meanwhile
      stopEverything();
      announcedLiveRef.current = false;          // say "connected" again
      updateStatus(message);
      if (await startCamera()) {
        connectToDashboard();
        diag('camera', 'restarted', { reason: message });
      } else {
        diag('camera', 'restart_failed', { reason: message });
      }
    }, () => wantStreamRef.current && !cameraLive());
  }

  /** The user's own Stop / Back: no automatic restart afterwards. */
  function userStop(why: string) {
    wantStreamRef.current = false;
    diag('camera', 'user_stop', { why });
    stopEverything();
  }

  function cameraLive(): boolean {
    const track = streamRef.current?.getVideoTracks()[0];
    return Boolean(track) && track!.readyState === 'live';
  }

  useEffect(() => {
    const lifecycle = new AppLifecycle({
      release: () => {
        diag('camera', 'released_background', {});
        stopEverything();
        updateStatus('Paused while the app is in the background');
      },
      restart: reason => { void restartStreaming(reason); },
      streamingWanted: () => wantStreamRef.current,
      cameraLive,
    });
    const subscription = AppState.addEventListener('change', next => {
      diag('app', 'app_state', { state: next, camera_live: cameraLive(), peer: Boolean(peerRef.current) });
      lifecycle.onAppState(next);
    });
    return () => subscription.remove();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /** Frames produced by THIS phone's encoder (null if the phone does not report it). */
  async function localFramesEncoded(): Promise<number | null> {
    const pc = peerRef.current;
    if (!pc) return null;
    try {
      const report = await pc.getStats();
      let frames: number | null = null;
      report.forEach((r: { type?: string; kind?: string; mediaType?: string; framesEncoded?: number; framesSent?: number }) => {
        if (r.type === 'outbound-rtp' && (r.kind === 'video' || r.mediaType === 'video')) {
          frames = r.framesEncoded ?? r.framesSent ?? frames;
        }
      });
      return frames;
    } catch {
      return null;
    }
  }

  // The server says whether pictures ARRIVE; the phone's own encoder says whether
  // the CAMERA produces them. Camera restarted only if it really stopped;
  // otherwise only the connection is redone (decideStall).
  useEffect(() => {
    if (!live) {
      return;
    }
    let frozenChecks = 0;
    let lastFrames: number | null = null;
    const timer = setInterval(() => {
      void (async () => {
        if (recoveryRef.current.running || AppState.currentState !== 'active') return;
        const frames = await localFramesEncoded();
        const advancing = frames === null || lastFrames === null ? null : frames > lastFrames;
        lastFrames = frames;
        try {
          const response = await fetch(
            `${BACKEND_URL}/stream/status?device=${encodeURIComponent(getDeviceId())}`,
            { headers: authHeaders() }
          );
          if (!response.ok) return;
          const s = (await response.json()) as {
            stalled?: boolean; last_frame_age_s?: number | null; server_loop_lag_max_s?: number | null;
          };
          const frozen = Boolean(s.stalled) || (s.last_frame_age_s ?? 0) > 6;
          frozenChecks = frozen ? frozenChecks + 1 : 0;
          const lag = s.server_loop_lag_max_s ?? 0;
          const decision = decideStall(frozenChecks, advancing, cameraLive(), lag);
          if (frozen) {
            diag('camera', 'stall_check', { frozen_checks: frozenChecks, advancing, camera_live: cameraLive(),
              frame_age_s: s.last_frame_age_s ?? null, server_lag_s: lag, decision });
          }
          if (decision !== 'none' && shouldConnectRef.current) {
            frozenChecks = 0;
            if (decision === 'restart_camera') {
              void restartStreaming('The camera stopped sending pictures - restarting it...');
            } else {
              updateStatus('Video not reaching the laptop - reconnecting (camera kept)...');
              recoverConnection();
            }
          }
        } catch {
          // Network blip: the peer watchdog handles real disconnections.
        }
      })();
    }, 4000);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [live]);

  // Supervisor (APK #6): while the user wants the assistant and the app is on
  // screen, the camera must come back by itself. Every 3 s: no camera / dead
  // track and no recovery running -> restart (backoff 3, 6, 12, max 20 s, so
  // never a restart loop); camera fine but not connected -> connect again.
  useEffect(() => {
    const timer = setInterval(() => {
      if (!mountedRef.current || !wantStreamRef.current || AppState.currentState !== 'active') return;
      if (recoveryRef.current.running || startingRef.current) return;
      const now = Date.now();
      if (!streamRef.current || !cameraLive()) {
        if (now - lastSupervisorRestartRef.current < supervisorDelayMs(supervisorFailuresRef.current)) return;
        lastSupervisorRestartRef.current = now;
        supervisorFailuresRef.current += 1;
        diag('camera', 'supervisor_restart', { has_stream: Boolean(streamRef.current), failures: supervisorFailuresRef.current });
        void restartStreaming('Camera lost - restarting it...');
        return;
      }
      supervisorFailuresRef.current = 0;
      if (!shouldConnectRef.current && retryTimerRef.current === null) {
        diag('camera', 'supervisor_connect', {});
        connectToDashboard();
      }
    }, 3000);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Physical orientation (the UI is locked to portrait): the server turns
  // every frame upright, so the AI, OCR, memory, warnings and dashboard get
  // a correctly oriented picture. Sensor only while streaming, 5 samples/s,
  // one tiny request only when the orientation changes.
  useEffect(() => {
    if (!live) {
      return;
    }
    let active = true;
    const tracker = new OrientationTracker();
    const send = (rotation: number) => {
      void fetch(`${BACKEND_URL}/stream/orientation`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ device_id: getDeviceId(), rotation }),
      }).catch(() => undefined);
    };
    send(0);                                   // new session: start upright
    let subscription: { remove: () => void } | null = null;
    void (async () => {
      try {
        if (!(await Accelerometer.isAvailableAsync()) || !active) return;
        Accelerometer.setUpdateInterval(200);
        subscription = Accelerometer.addListener(({ x, y, z }) => {
          const changed = tracker.push(x, y, z, Date.now());
          if (changed !== null) send(changed);
        });
        if (!active) subscription.remove();
      } catch (error) {
        console.warn('[WebRTC] Orientation sensor unavailable:', error);
      }
    })();
    return () => {
      active = false;
      subscription?.remove();
    };
  }, [live]);

  // ==========================================
  // 13. USER INTERFACE
  // ==========================================

  return (
    <View style={styles.container}>
      <Text style={styles.title}>
        Live Assistant
      </Text>

      <Text style={styles.status} accessibilityLiveRegion="polite">
        {live ? 'Camera on - streaming to the assistant' : status}
      </Text>

      {streamUrl ? (
        <RTCView
          streamURL={streamUrl}
          style={styles.preview}
          objectFit="contain"
          mirror={false}
        />
      ) : (
        <View style={styles.placeholder}>
          <Text style={styles.status}>
            Camera not started
          </Text>
        </View>
      )}

      <LiveAskPanel streaming={live} autoHandsFree={autoHandsFree}
        cameraStoppedByUser={!live && !wantStreamRef.current} />

      {/* Manual start buttons only when the user stopped the camera. During an AUTOMATIC
          reconnect they added ~130 px under the answer and overlapped "Repeat Answer" (APK #8,
          21:27) while doing nothing useful (the recovery restarts the camera itself). */}
      {!live && !wantStreamRef.current && (<>
      <Pressable
        style={[
          styles.button,
          (starting || !!streamUrl) && styles.disabled,
        ]}
        onPress={() => { void startCamera(); }}
        disabled={starting || !!streamUrl}
        accessibilityRole="button"
        accessibilityLabel="Start camera"
      >
        <Text style={styles.buttonText}>
          {starting
            ? 'Starting...'
            : 'Start WebRTC Camera'}
        </Text>
      </Pressable>

      <Pressable
        style={[
          styles.button,
          (!streamUrl || connecting) && styles.disabled,
        ]}
        onPress={connectToDashboard}
        disabled={!streamUrl || connecting}
        accessibilityRole="button"
        accessibilityLabel="Start streaming to the assistant"
      >
        <Text style={styles.buttonText}>
          Start Streaming
        </Text>
      </Pressable>
      </>)}

      <Pressable
        style={styles.stopButton}
        onPress={() => {
          userStop('stop button');
          AccessibilityInfo.announceForAccessibility('Camera and microphone stopped.');
        }}
        accessibilityRole="button"
        accessibilityLabel="Stop camera and microphone"
        accessibilityHint="Stops streaming and listening immediately"
      >
        <Text style={styles.stopText}>
          Stop camera and microphone
        </Text>
      </Pressable>

      <Pressable
        style={styles.secondaryButton}
        onPress={() => {
          userStop('back to home');
          onClose();
        }}
        accessibilityRole="button"
      >
        <Text style={styles.buttonText}>
          Back to Home
        </Text>
      </Pressable>
    </View>
  );
}

// ==========================================
// 13. STYLES
// ==========================================

const styles = StyleSheet.create({
  container: {
    flex: 1,
    width: '100%',
  },

  title: {
    color: '#FFFFFF',
    fontSize: 24,
    fontWeight: 'bold',
    textAlign: 'center',
    marginBottom: 12,
  },

  status: {
    color: '#FFFFFF',
    fontSize: 15,
    textAlign: 'center',
    marginBottom: 12,
  },

  // APK #7: a long answer squeezed the preview to zero height (flex 1 with no minimum) and
  // pushed the answer and the buttons off the screen. The preview keeps at least 22 % of the
  // screen; the answer scrolls inside its own area (LiveAskPanel).
  preview: {
    flex: 1,
    minHeight: MIN_PREVIEW_HEIGHT,
    width: '100%',
    backgroundColor: '#000000',
  },

  placeholder: {
    flex: 1,
    minHeight: MIN_PREVIEW_HEIGHT,
    backgroundColor: '#1E293B',
    justifyContent: 'center',
    alignItems: 'center',
    borderRadius: 12,
  },

  button: {
    backgroundColor: '#5DD6C0',
    padding: 14,
    borderRadius: 12,
    marginTop: 10,
    alignItems: 'center',
  },

  secondaryButton: {
    backgroundColor: '#94A3B8',
    padding: 12,
    borderRadius: 12,
    marginTop: 8,
    alignItems: 'center',
  },

  disabled: {
    opacity: 0.5,
  },

  stopButton: {
    backgroundColor: '#B91C1C',
    padding: 14,
    borderRadius: 12,
    marginTop: 10,
    alignItems: 'center',
    minHeight: 52,
    justifyContent: 'center',
  },

  stopText: {
    color: '#FFFFFF',
    fontSize: 17,
    fontWeight: 'bold',
  },

  buttonText: {
    color: '#101827',
    fontSize: 16,
    fontWeight: 'bold',
    textAlign: 'center',
  },
});
