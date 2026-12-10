const withBasePath = (path) => `${window.pikaraokeConfig.basePath}${path}`;
const socket = io({ path: window.pikaraokeConfig.socketioPath });
let mouseTimer = null;
let cursorVisible = false;
let nowPlaying = {};
let octopusInstance = null;
let showMenu = false;
let menuButtonVisible = false;
let autoplayConfirmed = false;
let volume = 0.85;
const bgMediaResumeDelay = 2000;
const bgVideoChoices = PikaraokeConfig.bgVideoChoices;
let currentVideoUrl = null;
let currentSubtitleUrl = null;
let subtitleEnginePromise = null;
let hlsInstance = null;
let idleTime = 0;
let screensaverTimeoutSeconds = PikaraokeConfig.screensaverTimeout;
let bg_playlist = [];
let bgMediaResumeTimeout = null;
let scoreReviews = {
  low: ["Na próxima você arrasa!"],
  mid: ["Mandou bem!"],
  high: ["Espetacular! Que show!"],
};
let isMaster = false;
let uiScale = null;
let clockIntervalId = null;
// Identifies the playback this screen is showing. Reported back to the server so
// events about a song that has already ended can't be applied to its successor.
let currentPlaybackId = null;

// Browser detection
const isSafari = /^((?!chrome|android).)*safari/i.test(navigator.userAgent);
const isMobileSafari = isSafari && (/iPhone|iPad|iPod/i.test(navigator.userAgent) || navigator.maxTouchPoints > 1);
const isChrome = /chrome/i.test(navigator.userAgent) && !/edg/i.test(navigator.userAgent);
const isFirefox = /firefox/i.test(navigator.userAgent);
const isEdge = /edg/i.test(navigator.userAgent);
const isSupportedBrowser = isSafari || isChrome || isFirefox || isEdge;

const isMediaPlaying = (media) =>
  !!(
    media.currentTime > 0 &&
    !media.paused &&
    !media.ended &&
    media.readyState > 2
  );

// Singers on a mic right now. A reaction names who it was aimed at only when there
// is more than one to choose from, as the phones only offer the choice then too.
let liveSingers = [];

const reactionAudience = (target) => {
  if (liveSingers.length < 2) return "";
  if (!target) return "para todos";
  const singer = liveSingers.find((s) => s.id === target);
  return singer ? `para ${singer.name || "Cantor"}` : "";
};

// jQuery animations run on requestAnimationFrame, which a browser stops in a hidden
// (covered or minimised) window. A fade whose callback does the real work, such as a
// pause, would then wait for focus; so a hidden window gets the end state at once.
const fadeVolume = (media, target, ms, done) => {
  $(media).stop(true);
  if (document.hidden) {
    media.volume = target;
    if (done) done();
    return;
  }
  $(media).animate({ volume: target }, ms, done);
};

const formatTime = (seconds) => {
  if (isNaN(seconds)) {
    return "00:00";
  }
  const totalSeconds = Math.floor(seconds);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const secs = totalSeconds % 60;
  const formattedMinutes = String(minutes).padStart(2, "0");
  const formattedSeconds = String(secs).padStart(2, "0");
  return `${formattedMinutes}:${formattedSeconds}`;
}

const releaseProbeVideo = (probe) => {
  probe.pause();
  probe.removeAttribute('src');
  probe.load();
};

const testAutoplayCapability = async () => {
  // Test if autoplay with audio is allowed using a real video file
  const testVideo = document.createElement('video');
  try {
    testVideo.playsInline = true;
    testVideo.muted = true;  // Start muted (always allowed)
    testVideo.src = withBasePath("/static/video/test_autoplay.mp4");

    // Wait for video to be ready
    await new Promise((resolve, reject) => {
      testVideo.onloadeddata = resolve;
      testVideo.onerror = reject;
    });

    await testVideo.play();
    // Now try to unmute - this is the real test
    testVideo.muted = false;
    testVideo.volume = 0.01;

    // Brief delay to let browser enforce policy
    await new Promise(resolve => setTimeout(resolve, 500));

    // Check if browser paused or muted the video
    const autoplayBlocked = testVideo.muted || testVideo.paused;
    // Release before handleConfirmation starts the background media: pausing
    // leaves the decoded stream held, and a device with a media pipeline limit
    // counts this probe against it for the rest of the session.
    releaseProbeVideo(testVideo);
    if (autoplayBlocked) {
      revealSplash();
      $('#permissions-modal').addClass('is-active');
    } else {
      handleConfirmation();
    }
  } catch (e) {
    // Autoplay blocked
    console.log("Autoplay error thrown", e);
    releaseProbeVideo(testVideo);
    revealSplash();
    $('#permissions-modal').addClass('is-active');
  }
};

// The screen opens hidden and is revealed once its pieces are ready, so the QR code,
// logo, address, background video and music arrive together instead of one by one.
const SPLASH_ENTRANCE_TIMEOUT_MS = 8000;
// Music rises over the same time the screen fades in, so they read as one entrance.
const SPLASH_FADE_MS = 1600;
let splashAssetsReady = Promise.resolve();

const isSplashBooting = () => document.body.classList.contains('splash-booting');

const whenLoaded = (el, readyEvent, isReady) =>
  new Promise((resolve) => {
    if (isReady()) return resolve();
    el.addEventListener(readyEvent, resolve, { once: true });
    el.addEventListener('error', resolve, { once: true });
  });

const prepareSplashEntrance = async () => {
  if (!isSplashBooting()) return;
  const pending = [];
  document.querySelectorAll('#qr-code img, #logo-container img').forEach((img) => {
    pending.push(whenLoaded(img, 'load', () => img.complete));
  });
  if (document.fonts && document.fonts.ready) pending.push(document.fonts.ready);

  if (!PikaraokeConfig.disableBgVideo && bgVideoChoices.length > 0) {
    const bgVideo = getBackgroundVideoPlayer();
    bgVideo.preload = 'auto';
    bgVideo.setAttribute('src', getRandomBgVideo());
    bgVideo.dataset.preloaded = 'true';
    pending.push(whenLoaded(bgVideo, 'loadeddata', () => bgVideo.readyState >= 2));
  }
  if (!PikaraokeConfig.disableBgMusic && bg_playlist.length > 0) {
    const audio = getBackgroundMusicPlayer();
    audio.preload = 'auto';
    audio.setAttribute('src', getNextBgMusicSong());
    pending.push(whenLoaded(audio, 'canplaythrough', () => audio.readyState >= 3));
  }
  // A slow or missing piece must never keep the screen dark.
  await Promise.race([
    Promise.all(pending),
    new Promise((resolve) => setTimeout(resolve, SPLASH_ENTRANCE_TIMEOUT_MS)),
  ]);
};

const revealSplash = () => document.body.classList.remove('splash-booting');

const handleConfirmation = async () => {
  $('#permissions-modal').removeClass('is-active');
  await splashAssetsReady;
  autoplayConfirmed = true;
  revealSplash();
  updateBackgroundMediaState(true);
  loadNowPlaying();
};

const hideVideo = () => {
  $("#video-container").hide();
}

const stopVideoPlayback = () => {
  currentVideoUrl = null;
  currentPlaybackId = null;
  if (hlsInstance) {
    hlsInstance.destroy();
    hlsInstance = null;
  }
  const video = getVideoPlayer();
  video.pause();
  $("#video-source").attr("src", "");
  video.load();
  hideVideo();
  if (window.__scClear) window.__scClear();
}

const endSong = async (reason = null, showScore = false) => {
  // Claim the playback up front: the score screen below can run for seconds, and
  // the server must be told which song ended, not which one is current by then.
  const endedPlaybackId = currentPlaybackId;
  currentPlaybackId = null;
  if (showScore && !PikaraokeConfig.disableScore) {
    await startScore(withBasePath("/static/"));
  }
  // A song that started during the score screen has loaded itself into the
  // player already; tearing down now would leave the screen black.
  if (currentPlaybackId === null) {
    $("#now-playing").fadeOut();
    stopVideoPlayback();
  }
  if (isMaster) {
    socket.emit("end_song", reason, endedPlaybackId);
  } else {
    console.log("Slave active (read-only): skipping end_song emission");
  }
}

const getBackgroundMusicPlayer = () => document.getElementById('background-music');
const getBackgroundVideoPlayer = () => document.getElementById('bg-video');
// No withBasePath: the server built these with url_for, which already carries
// the base path.
const getRandomBgVideo = () =>
  bgVideoChoices[Math.floor(Math.random() * bgVideoChoices.length)];
const getVideoPlayer = () => $("#video")[0]

const getNextBgMusicSong = () => {
  let currentSong = getBackgroundMusicPlayer().getAttribute('src');
  let nextSong = bg_playlist[0];
  if (currentSong) {
    let currentIndex = bg_playlist.indexOf(currentSong);
    if (currentIndex >= 0 && currentIndex < bg_playlist.length - 1) {
      nextSong = bg_playlist[currentIndex + 1];
    }
  }
  return nextSong;
}

const playBGMusic = async (play) => {
  const audio = getBackgroundMusicPlayer();
  // The fade-out defers pause() into its completion callback, and isMediaPlaying
  // reads true until it lands, so without this a toggle inside the fade window
  // is skipped as redundant and the stale pause inverts the element.
  $(audio).stop(true);
  if (play) {
    if (PikaraokeConfig.disableBgMusic) return;
    if (!autoplayConfirmed) return;
    if (bg_playlist.length === 0) return;

    if (!audio.getAttribute('src')) audio.setAttribute('src', getNextBgMusicSong());

    if (!isMediaPlaying(audio)) {
      audio.volume = 0;
      if (audio.readyState <= 2) await audio.load();
      await audio.play().catch(e => console.log("Autoplay blocked (music)"));
    }
    fadeVolume(audio, PikaraokeConfig.bgMusicVolume, SPLASH_FADE_MS);
  } else {
    if (audio) {
      fadeVolume(audio, 0, 2000, () => audio.pause());
    }
  }
}

const playBGVideo = async (play) => {
  const bgVideo = getBackgroundVideoPlayer();
  const bgVideoContainer = $('#bg-video-container');

  if (play) {
    if (PikaraokeConfig.disableBgVideo) return;
    if (!autoplayConfirmed) return;
    if (bgVideoChoices.length === 0) return;

    if (isMediaPlaying(bgVideo)) return;
    // A fresh video per idle spell, looping until the next song starts. Some
    // backgrounds run ten seconds and are cut to loop, so swapping them out
    // while the splash is up reads as a fault.
    // The opening one was loaded while the screen was still hidden.
    if (bgVideo.dataset.preloaded) delete bgVideo.dataset.preloaded;
    else bgVideo.setAttribute("src", getRandomBgVideo());
    if (bgVideo.readyState <= 2) await bgVideo.load();
    bgVideo.play().catch(() => console.log("Autoplay blocked (video)"));
    bgVideoContainer.fadeIn(2000);
  } else {
    if (bgVideo && isMediaPlaying(bgVideo)) {
      bgVideo.pause();
      bgVideoContainer.fadeOut(2000);
    }
  }
}

const shouldBackgroundMediaPlay = () => {
  if (!autoplayConfirmed || nowPlaying.now_playing || nowPlaying.loading_song) return false;
  // A queued song with autoplay on is a brief splash-delay gap before it starts,
  // so hold the background off. With autoplay off that song waits indefinitely
  // for its singer, so play the background through the wait rather than go dark.
  return !nowPlaying.up_next || !nowPlaying.autoplay;
};

let splashLoadingTimer = null;
let splashLoadingProgress = 0;

const showSplashLoading = (title, singer, youtubeId, statusText) => {
  const $card = $("#splash-loading-card");
  if (!$card.length) return;
  $("#splash-loading-title").text(title || "Carregando música...");
  $("#splash-loading-singer").text(singer ? "🎤 " + singer : "").toggle(Boolean(singer));
  $("#splash-loading-status").text(statusText || "Preparando vídeo...");
  const $thumb = $("#splash-loading-thumb");
  if (youtubeId) {
    $thumb.attr("src", "https://img.youtube.com/vi/" + encodeURIComponent(youtubeId) + "/mqdefault.jpg").show();
  } else {
    $thumb.hide();
  }

  if (!$card.is(":visible")) {
    splashLoadingProgress = 12;
    $("#splash-loading-fill").css("width", "12%");
    $card.stop(true, true).fadeIn(220);
  }
  if (!splashLoadingTimer) {
    splashLoadingTimer = setInterval(() => {
      // Smoothly ease toward 90% while server buffers 1080p stream; finishes to 100% on video play
      splashLoadingProgress += (90 - splashLoadingProgress) * 0.14;
      $("#splash-loading-fill").css("width", Math.min(90, splashLoadingProgress).toFixed(1) + "%");
    }, 320);
  }
};

const hideSplashLoading = (completed = false) => {
  if (splashLoadingTimer) {
    clearInterval(splashLoadingTimer);
    splashLoadingTimer = null;
  }
  const $card = $("#splash-loading-card");
  if (!$card.length || !$card.is(":visible")) return;
  if (completed) {
    $("#splash-loading-fill").css("width", "100%");
    setTimeout(() => $card.stop(true, true).fadeOut(220), 140);
  } else {
    $card.stop(true, true).fadeOut(180);
  }
};

// Asserts both media's desired state rather than acting on the one that moved,
// so turning either off leaves the other playing. playBGMusic(true) means "do
// not start" when the preference is off, so the caller resolves it here.
const applyBackgroundMediaState = () => {
  const shouldPlay = shouldBackgroundMediaPlay();
  playBGMusic(shouldPlay && !PikaraokeConfig.disableBgMusic);
  playBGVideo(shouldPlay && bgVideoChoices.length > 0 && !PikaraokeConfig.disableBgVideo);
};

const updateBackgroundMediaState = (immediate = false) => {
  // Clear any pending resume
  if (bgMediaResumeTimeout) {
    clearTimeout(bgMediaResumeTimeout);
    bgMediaResumeTimeout = null;
  }

  if (immediate || !shouldBackgroundMediaPlay()) {
    applyBackgroundMediaState();
    return;
  }
  bgMediaResumeTimeout = setTimeout(() => {
    bgMediaResumeTimeout = null;
    applyBackgroundMediaState();
  }, bgMediaResumeDelay);
};

// dedupeKey holds a recurring status to one slot, so a flapping socket does not
// pile identical connection-lost toasts.
const flashNotification = (message, categoryClass, { dedupeKey } = {}) => {
  const $stack = $("#splash-notification");
  if (dedupeKey && $stack.find(`[data-dedupe="${dedupeKey}"]`).length) return;
  const $toast = window.addToast($stack, message, categoryClass, { closeable: false });
  if (dedupeKey) $toast.attr("data-dedupe", dedupeKey);
}

const setupScreensaver = () => {
  if (screensaverTimeoutSeconds > 0) {
    setInterval(() => {
      let screensaver = document.getElementById('screensaver');
      let video = getVideoPlayer();
      if (isMediaPlaying(video) || cursorVisible) {
        idleTime = 0;
      }
      if (idleTime >= screensaverTimeoutSeconds) {
        if (screensaver.style.visibility === 'hidden') {
          screensaver.style.visibility = 'visible';
          playBGVideo(false);
          startScreensaver(); // depends on upstream screensaver.js import
        }
        if (idleTime > screensaverTimeoutSeconds + 36000) idleTime = screensaverTimeoutSeconds;
      } else {
        if (screensaver.style.visibility === 'visible') {
          screensaver.style.visibility = 'hidden';
          stopScreensaver(); // depends on upstream screensaver.js import
          updateBackgroundMediaState(true);
        }
      }
      idleTime++;
    }, 1000)
  }
}

// Server-rendered once at page load, then kept current from now_playing updates
// because the splash screen is a long-lived display that never reloads.
let sessionName = null;

const renderSessionName = () => {
  $("#session-name")
    .text(sessionName || "")
    .toggle(Boolean(sessionName) && !PikaraokeConfig.hideSessionName);
};

// Inject the 78KB ASS renderer on first use, so a library with no .ass
// sidecars never loads it. Cached: injected at most once.
const ensureSubtitleEngine = () => {
  if (window.SubtitlesOctopus) return Promise.resolve();
  if (!subtitleEnginePromise) {
    subtitleEnginePromise = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = withBasePath("/static/js/subtitles-octopus.js");
      script.onload = resolve;
      script.onerror = reject;
      document.head.appendChild(script);
    });
  }
  return subtitleEnginePromise;
};

const buildOctopus = (subtitleUrl, video) => {
  const options = {
    video: video,
    subUrl: subtitleUrl,
    fonts: [
      withBasePath("/static/fonts/Arial.ttf"),
      withBasePath("/static/fonts/DroidSansFallback.ttf"),
    ],
    debug: true,
    workerUrl: withBasePath("/static/js/subtitles-octopus-worker.js"),
  };
  try {
    octopusInstance = new SubtitlesOctopus(options);
    scaleSubtitleCanvas();
  } catch (e) { console.error(e); }
};

// now_playing fires on every queue change, so rebuild only when the subtitle
// URL changes - else a phone enqueue tears down the TV's wasm worker mid-song.
const updateSubtitles = (subtitleUrl, video) => {
  if (subtitleUrl === currentSubtitleUrl) return;
  currentSubtitleUrl = subtitleUrl;
  if (octopusInstance) {
    octopusInstance.dispose();
    octopusInstance = null;
  }
  if (!subtitleUrl || !video) return;
  if (window.SubtitlesOctopus) {
    buildOctopus(subtitleUrl, video);
    return;
  }
  ensureSubtitleEngine()
    .then(() => {
      // Skip if a newer song changed the target while the script loaded.
      if (currentSubtitleUrl === subtitleUrl) buildOctopus(subtitleUrl, video);
    })
    .catch((e) => console.error(e));
};

const handleNowPlayingUpdate = (np) => {
  nowPlaying = np;
  if (np.session_name !== sessionName) {
    sessionName = np.session_name;
    renderSessionName();
  }
  currentPlaybackId = np.playback_id ?? null;

  // The server ended the song (skip, clear queue, transpose): stop rather than
  // play on from the buffer, whose stream files have already been deleted.
  if (!np.now_playing_url && currentVideoUrl) {
    stopVideoPlayback();
  }

  // Show sleek loading progress bar on the TV while server resolves & buffers 1080p stream
  if (np.loading_song && !np.now_playing) {
    showSplashLoading(
      np.loading_song.title,
      np.loading_song.user,
      np.loading_song.youtube_id,
      "Preparando vídeo..."
    );
  } else if (!np.now_playing_url) {
    hideSplashLoading(false);
  }

  if (np.now_playing) {

    // Handle updating now playing HTML
    const $nowPlayingSong = $("#now-playing-song")
      .empty()
      .append($("<span>").text(np.now_playing), " ");
    if (np.now_playing_transpose !== 0) {
      $nowPlayingSong.append(
        `<span class='is-size-6 has-text-success'><b>Key</b>: ${getSemitonesLabel(np.now_playing_transpose)} </span>`
      );
    }
    $("#now-playing-singer").text(np.now_playing_user);
    $("#now-playing").fadeIn();
  } else {
    $("#now-playing").fadeOut();
  }
  if (np.up_next) {
    $("#up-next-song").text(np.up_next);
    $("#up-next-singer").text(np.next_user);
    $("#up-next").fadeIn();
  } else {
    $("#up-next").fadeOut();
  }

  // The join code is shown large while the screen has nothing to play or wait for.
  const $qr = $("#qr-code");
  $qr.toggleClass("splash-idle", !np.now_playing && !np.loading_song && !np.up_next);
  // The first update only settles the size; later ones animate it.
  if (!$qr.hasClass("splash-animated")) setTimeout(() => $qr.addClass("splash-animated"), 100);

  // Update bg music and video state
  if (np.now_playing || np.up_next) {
    idleTime = 0;
  }
  updateBackgroundMediaState();

  const video = getVideoPlayer();

  updateSubtitles(np.now_playing_subtitle_url, video);

  if (np.now_playing_url && np.now_playing_url !== currentVideoUrl) {
    showSplashLoading(
      np.now_playing,
      np.now_playing_user,
      np.now_playing_youtube_id,
      "Iniciando reprodução..."
    );
    currentVideoUrl = np.now_playing_url;
    const streamUrl = np.now_playing_url;
    $("#video-source").attr("src", "");
    video.load();
    $("#video-source").attr("src", streamUrl);

    // A screen loading mid-song - a second screen, or this one reloaded - picks the
    // song up where it is. hls.js starts there; a plain <video> seeks once it can.
    const resumeAt = np.now_playing_position || 0;
    // Seed the readout for the new song so the block never reappears showing the
    // previous song's final time, before the first timeupdate lands.
    $("#current").text(formatTime(resumeAt));
    const seekOnceLoaded = () => {
      if (resumeAt) {
        video.addEventListener("loadedmetadata", () => { video.currentTime = resumeAt; }, { once: true });
      }
    };

    if (streamUrl.endsWith('.m3u8')) {
      const useNativeHLS = video.canPlayType('application/vnd.apple.mpegurl') && !isChrome && !isEdge && !isMobileSafari;
      if (useNativeHLS) {
        video.src = streamUrl;
        seekOnceLoaded();
      } else {
        if (hlsInstance) { hlsInstance.destroy(); hlsInstance = null; }
        hlsInstance = new Hls({ startPosition: resumeAt });
        hlsInstance.loadSource(streamUrl);
        hlsInstance.attachMedia(video);
      }
    } else {
      seekOnceLoaded();
    }

    video.load();
    if (volume !== np.volume) {
      volume = np.volume;
      video.volume = volume;
    }

    const duration = $("#duration");
    if (np.now_playing_duration) {
      duration.text(`/${formatTime(np.now_playing_duration)}`);
      duration.show();
    } else {
      duration.hide();
    }

    $("#video-container").show();

    video.play().catch(err => {
      console.error('Play failed:', err);
      // Retry once if it was an autoplay block
      setTimeout(() => video.play(), 1000);
    });

    // Start-failure detection is server-side and progress-aware (the server ends
    // a song that never confirms a start while the transcode has stalled). A
    // client timer that fires "failed to start" whenever the video is not playing
    // at that instant used to kill a song that had started and was merely
    // buffering during a long transcode, and a restored or stale tab could fire it
    // for the whole kiosk - so it is gone.
  }
}

async function loadNowPlaying() {
  handleNowPlayingUpdate(await $.get(withBasePath("/api/now_playing")));
}

const setupOverlayMenus = () => {
  if (PikaraokeConfig.hideOverlay) {
    $('#bottom-container').hide();
    $('#top-container').hide();
  }
  $("#menu a").fadeOut(); // start hidden
  const triggerInactivity = () => {
    mouseTimer = null;
    document.body.style.cursor = 'none';
    cursorVisible = false;
    $("#menu a").fadeOut();
    if (PikaraokeConfig.showSplashClock) {
      setTimeout(() => {
        if (!cursorVisible) $("#clock").fadeIn();
      }, 1000);
    }
    menuButtonVisible = false;
  };

  document.onmousemove = function () {
    if (mouseTimer) window.clearTimeout(mouseTimer);
    if (!cursorVisible) {
      document.body.style.cursor = 'default';
      cursorVisible = true;
    }
    if (!menuButtonVisible) {
      $("#menu a").fadeIn();
      $("#clock").hide();
      menuButtonVisible = true;
    }
    mouseTimer = window.setTimeout(triggerInactivity, 5000);
  };

  // Set initial state to hidden
  triggerInactivity();
  $('#menu a').click(function () {
    if (showMenu) {
      $('#menu-container').hide();
      $('#menu-container iframe').attr('src', '');
      showMenu = false;
    } else {
      $("#menu-container").show();
      $("#menu-container iframe").attr("src", withBasePath("/"));
      showMenu = true;
    }
  });
  $('#menu-background').click(function () {
    if (showMenu) {
      $(".navbar-burger").click();
    }
  });
}

const setupVideoPlayer = () => {
  $('#video-container').hide();
  const video = getVideoPlayer();
  video.addEventListener("playing", () => {
    hideSplashLoading(true);
  });
  video.addEventListener("play", () => {
    $("#video-container").show();
    if (isMaster) {
      // Capture the id now, not when the timer fires: a song skipped inside this
      // delay must not have its late "started" report applied to the next one.
      const startedPlaybackId = currentPlaybackId;
      setTimeout(() => { socket.emit("start_song", startedPlaybackId) }, 1200);
    }
  });

  // Every playing tab beacons its position (with the playback it is on) once a
  // second. The server uses these beacons both to keep the position current and
  // to elect the master: the master must be a tab that is actually playing the
  // current playback, so a dead or restored tab that merely registered cannot
  // hold the seat. The server accepts the position only from the master and
  // ignores beacons for a playback other than the one loaded.
  setInterval(() => {
    if (isMediaPlaying(video)) {
      socket.emit("playback_position", video.currentTime, currentPlaybackId);
    }
  }, 1000);

  video.addEventListener("ended", () => { endSong("complete", true); });
  // Teardown nulls currentVideoUrl, then video.load() fires a final timeupdate at
  // 0; the guard keeps that zero off the readout, which fades out with the block.
  video.addEventListener("timeupdate", (e) => {
    if (currentVideoUrl) $("#current").text(formatTime(video.currentTime));
  });
  $("#video source")[0].addEventListener("error", (e) => {
    if (isMediaPlaying(video)) {
      endSong("error while playing");
    }
  });
  window.addEventListener(
    'beforeunload',
    function (event) {
      if (isMediaPlaying(video)) {
        endSong("splash screen closed");
      }
    },
    true
  );
}

const setupBackgroundMusicPlayer = () => {
  const playlistLoaded = $.get(withBasePath("/api/bg_playlist"), function (data) {
    if (data) bg_playlist = data;
  });
  const bgMusic = getBackgroundMusicPlayer();
  bgMusic.addEventListener("ended", async () => {
    bgMusic.setAttribute('src', getNextBgMusicSong());
    await bgMusic.load();
    await bgMusic.play();
  });
  return playlistLoaded;
}

const handleUnsupportedBrowser = () => {
  if (!isSupportedBrowser) {
    let modalContents = document.getElementById("permissions-modal-content");
    let warningMessage = document.createElement("p");
    warningMessage.classList.add("notification", "is-warning");
    warningMessage.innerHTML =
      PikaraokeConfig.translations.unsupportedBrowser;
    modalContents.prepend(warningMessage);
  }
}

const startClock = () => {
  if (clockIntervalId) return;
  const update = () => {
    const el = document.getElementById('clock');
    if (el) el.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: true });
  };
  update();
  clockIntervalId = setInterval(update, 1000);
}

const stopClock = () => {
  if (!clockIntervalId) return;
  clearInterval(clockIntervalId);
  clockIntervalId = null;
}

const PREFERENCE_EFFECTS = {
  disable_bg_video:    (v) => { PikaraokeConfig.disableBgVideo = v; applyBackgroundMediaState(); },
  disable_bg_music:    (v) => { PikaraokeConfig.disableBgMusic = v; applyBackgroundMediaState(); },
  disable_score:       (v) => { PikaraokeConfig.disableScore = v; },
  show_splash_clock:   (v) => {
    PikaraokeConfig.showSplashClock = v;
    v ? startClock() : (stopClock(), $("#clock").hide());
  },
  hide_overlay:        (v) => {
    PikaraokeConfig.hideOverlay = v;
    $("#bottom-container, #top-container").toggle(!v);
  },
  hide_url:            (v) => { $(".splash-url").toggle(!v); },
  hide_qr_code:        (v) => { $(".splash-qr-image").toggle(!v); },
  hide_logo:           (v) => { $("#logo-container img.logo").toggle(!v); },
  hide_session_name:   (v) => {
    PikaraokeConfig.hideSessionName = v;
    renderSessionName();
  },
  bg_music_volume:     (v) => {
    PikaraokeConfig.bgMusicVolume = v;
    const player = getBackgroundMusicPlayer();
    if (isMediaPlaying(player)) fadeVolume(player, v, 1000);
  },
  screensaver_timeout: (v) => {
    screensaverTimeoutSeconds = v;
    PikaraokeConfig.screensaverTimeout = v;
  },
  splash_scale:        (v) => {
    PikaraokeConfig.splashScale = v;
    applyUIScale(effectiveUIScale());
  },
};

const parsePreferenceValue = (value) => {
  if (typeof value !== "string") return value;
  if (value === "True") return true;
  if (value === "False") return false;
  const num = Number(value);
  return !isNaN(num) && value.trim() !== "" ? num : value;
};

const applyPreferenceUpdate = (data) => {
  const effect = PREFERENCE_EFFECTS[data.key];
  if (effect) effect(parsePreferenceValue(data.value));
};

const applyPreferencesReset = (defaults) => {
  Object.entries(defaults).forEach(([key, value]) => applyPreferenceUpdate({ key, value }));
};

const setupSocketEvents = () => {
  socket.on('connect', () => {
    console.log('Socket connected');
    socket.emit("register_splash");
  });
  socket.on('network_changed', (data) => {
    $(".guest-url").text(data.url);
    $(".guest-qr").attr("src", PikaraokeConfig.qrCodeUrl + "?t=" + Date.now());
  });
  socket.on('splash_role', (role) => {
    isMaster = (role === "master");
    // A screen caught mid-catch-up must not set the pace for the others.
    if (isMaster) getVideoPlayer().playbackRate = 1;
    console.log("Splash role assigned:", role, isMaster ? "(Master active)" : "(Slave active - read-only)");
  });
  socket.on('connect_error', (error) => {
    console.error('Connection error:', error);
    flashNotification(PikaraokeConfig.translations.socketConnectionLost, "is-danger", { dedupeKey: "connection-lost" });
  });
  socket.on('disconnect', (reason) => {
    console.warn('Socket disconnected:', reason);
    flashNotification(PikaraokeConfig.translations.socketConnectionLost, "is-danger", { dedupeKey: "connection-lost" });
  });
  // Pause, play and skip act at once: a fade made the pause lag a second behind the
  // button while play was instant, and stalled entirely in a window left unfocused.
  socket.on('pause', () => {
    const video = getVideoPlayer();
    $(video).stop(true);
    if (!video.paused) video.pause();
  });
  socket.on('play', () => {
    const video = getVideoPlayer();
    $(video).stop(true);
    if (video.paused) video.play().catch(() => {});
  });
  socket.on('skip', (reason) => {
    const video = getVideoPlayer();
    $("#now-playing").fadeOut();
    $(video).stop(true);
    video.pause();
    hideVideo();
  });
  socket.on('volume', (val) => {
    const video = getVideoPlayer();
    // A short ramp instead of a jump, so a change is quick but never clicks.
    let target = Number(val);
    if (val === "up") target = Math.min(1, video.volume + 0.1);
    else if (val === "down") target = Math.max(0, video.volume - 0.1);
    fadeVolume(video, target, 120);
  });
  socket.on('restart', () => {
    const video = getVideoPlayer();
    video.currentTime = 0;
    if (video.paused) video.play().catch(() => {});
    if (isMaster && currentPlaybackId) {
      socket.emit('playback_position', 0, currentPlaybackId);
    }
  });
  socket.on('seek', (targetSeconds) => {
    const video = getVideoPlayer();
    if (!video || !isFinite(targetSeconds)) return;
    let target = Math.max(0, Number(targetSeconds));
    if (isFinite(video.duration) && video.duration > 0) {
      target = Math.min(target, Math.max(0, video.duration - 0.5));
    } else if (video.seekable && video.seekable.length > 0) {
      const maxSeek = video.seekable.end(video.seekable.length - 1);
      if (isFinite(maxSeek) && maxSeek > 0) {
        target = Math.min(target, Math.max(0, maxSeek - 0.5));
      }
    }
    try {
      video.currentTime = target;
    } catch (_e) {}
    if (isMaster && currentPlaybackId) {
      socket.emit('playback_position', target, currentPlaybackId);
    }
  });
  socket.on("notification", (data) => {
    const notification = data.split("::");
    const message = notification[0];
    const categoryClass = notification.length > 1 ? notification[1] : "is-primary";
    flashNotification(message, categoryClass);
  });
  socket.on("now_playing", handleNowPlayingUpdate);
  socket.on("preferences_update", applyPreferenceUpdate);
  socket.on("preferences_reset", applyPreferencesReset);
  socket.on("score_phrases_update", (phrases) => { scoreReviews = phrases; });

  // PalcoLivre real-time TV overlays (reactions, comments, votes, live vocal HUD)
  socket.on("party_reaction", (data) => {
    if (!data || data.show_on_tv === false) return;
    const layer = document.getElementById("party-reactions-layer");
    if (!layer) return;
    const el = document.createElement("div");
    el.className = "party-floating-reaction";
    const leftPct = 8 + Math.random() * 62;
    const driftPx = Math.round((Math.random() - 0.5) * 90);
    el.style.left = `${leftPct}%`;
    el.style.setProperty("--drift", `${driftPx}px`);
    const emojiSpan = document.createElement("span");
    emojiSpan.className = "emoji";
    emojiSpan.textContent = data.emoji || "🔥";
    const senderSpan = document.createElement("span");
    senderSpan.className = "sender";
    senderSpan.textContent = data.sender || "";
    el.appendChild(emojiSpan);
    if (data.sender) el.appendChild(senderSpan);
    if (data.label) {
      const labelSpan = document.createElement("span");
      labelSpan.className = `reaction-label is-${data.group || "neutral"}`;
      labelSpan.textContent = data.label;
      el.appendChild(labelSpan);
    }
    const audience = reactionAudience(data.target);
    if (audience) {
      const audienceSpan = document.createElement("span");
      audienceSpan.className = "reaction-audience";
      audienceSpan.textContent = audience;
      el.appendChild(audienceSpan);
    }
    layer.appendChild(el);
    setTimeout(() => el.remove(), 4400);
  });

  socket.on("party_comment", (data) => {
    if (!data || data.show_on_tv === false) return;
    const layer = document.getElementById("party-comments-layer");
    if (!layer) return;
    const item = document.createElement("div");
    item.className = "party-tv-comment";
    const author = document.createElement("span");
    author.className = "comment-author";
    author.textContent = `${data.sender || "Convidado"}:`;
    const body = document.createElement("span");
    body.textContent = data.text || "";
    item.appendChild(author);
    item.appendChild(body);
    layer.appendChild(item);
    while (layer.children.length > 4) layer.removeChild(layer.firstChild);
    setTimeout(() => {
      item.style.transition = "opacity 0.5s ease";
      item.style.opacity = "0";
      setTimeout(() => item.remove(), 550);
    }, 8500);
  });

  socket.on("party_comments_cleared", () => {
    const layer = document.getElementById("party-comments-layer");
    if (layer) layer.innerHTML = "";
  });

  // ---- Live singer cards (right edge, stacked, one per phone with its mic on) ----
  const SC_H = 84, SC_GAP = 10, SC_STALE_MS = 4500;
  const scCards = new Map(); // id -> { el, seen, name }

  function scLayout() {
    const hud = document.getElementById("live-scoring-hud");
    if (!hud) return;
    const live = [...scCards.values()].filter((c) => !c.leaving);
    const n = live.length;
    const total = n * SC_H + Math.max(0, n - 1) * SC_GAP;
    // Shrink the whole stack if many singers would not fit the screen height.
    const scale = Math.min(1, (window.innerHeight * 0.84) / Math.max(total, 1));
    hud.style.transform = `scale(${scale})`;
    live.forEach((c, i) => {
      const y = -total / 2 + i * (SC_H + SC_GAP);
      c.el.style.setProperty("--y", y + "px");
      c.el.style.transform = `translate(0, ${y}px)`;
    });
  }

  function scBuild(id) {
    const el = document.createElement("div");
    el.className = "singer-card is-entering";
    el.innerHTML =
      '<div class="sc-name"></div>' +
      '<div class="sc-row"><span class="sc-note">--</span><span class="sc-streak"></span>' +
      '<span class="sc-score"><span class="v">0</span> <small>pts</small></span></div>' +
      '<div class="sc-meter"><div class="sc-meter-fill"></div></div>';
    document.getElementById("live-scoring-hud").appendChild(el);
    const card = { el, seen: Date.now(), leaving: false, id };
    scCards.set(id, card);
    scLayout();
    // Next frame: drop the entering offset so it slides in from the right.
    requestAnimationFrame(() => requestAnimationFrame(() => {
      el.classList.remove("is-entering");
      el.classList.add("is-in");
    }));
    return card;
  }

  function scRemove(id) {
    const c = scCards.get(id);
    if (!c) return;
    c.leaving = true;
    c.el.classList.remove("is-in");
    c.el.classList.add("is-leaving");
    scCards.delete(id);
    scLayout();
    setTimeout(() => c.el.remove(), 500);
  }

  function scUpdate(list) {
    if (!nowPlaying.now_playing) list = [];
    const ids = new Set();
    list.forEach((s) => {
      ids.add(s.id);
      const c = scCards.get(s.id) || scBuild(s.id);
      c.seen = Date.now();
      const q = (sel) => c.el.querySelector(sel);
      q(".sc-name").textContent = s.name || "Cantor";
      q(".sc-note").textContent = s.note || "--";
      q(".sc-score .v").textContent = String(s.score || 0);
      q(".sc-streak").textContent = s.streak > 1 ? `🔥 ${s.streak}x` : "";
      q(".sc-meter-fill").style.width = `${Math.min(100, s.live || 0)}%`;
      c.el.classList.toggle("is-singing", !!s.singing);
    });
    // Phones missing from a fresh list have stopped: they leave the stack.
    [...scCards.keys()].forEach((id) => { if (id !== "server-mic" && !ids.has(id)) scRemove(id); });
  }

  socket.on("scoring_singers", (list) => {
    liveSingers = Array.isArray(list) ? list : [];
    scUpdate(liveSingers);
  });

  // A phone whose mic went quiet sends no more frames, so no new list arrives.
  setInterval(() => {
    const now = Date.now();
    [...scCards.values()].forEach((c) => { if (now - c.seen > SC_STALE_MS) scRemove(c.id); });
  }, 1000);
  window.addEventListener("resize", scLayout);
  window.__scClear = () => [...scCards.keys()].forEach((id) => scRemove(id));

  // The mic plugged into the TV's computer has no phone and no name of its own:
  // it shows as one card under the name of whoever is up.
  socket.on("scoring_telemetry", (t) => {
    if (!t || t.active_source !== "server_mic" || !nowPlaying.now_playing) return;
    if (!(t.is_singing || t.voiced_frames > 0)) return;
    const id = "server-mic";
    const c = scCards.get(id) || scBuild(id);
    c.seen = Date.now();
    const q = (sel) => c.el.querySelector(sel);
    q(".sc-name").textContent = nowPlaying.now_playing_user || "Microfone";
    q(".sc-note").textContent = t.note_name || "--";
    q(".sc-score .v").textContent = String(t.overall_score || t.live_score || 0);
    q(".sc-streak").textContent = t.streak > 1 ? `🔥 ${t.streak}x` : "";
    q(".sc-meter-fill").style.width = `${Math.min(100, Math.round((t.rms || 0) * 600))}%`;
    c.el.classList.toggle("is-singing", !!t.is_singing);
  });

  socket.on("playback_position", (position) => {
    if (!isMaster) {
      const video = getVideoPlayer();
      if (isMediaPlaying(video)) {
        // Positive when this screen is behind the master.
        const drift = position - video.currentTime;
        if (Math.abs(drift) > 2) {
          console.log("Slave drifting, syncing position to:", position);
          video.currentTime = position;
        } else {
          // A seek lands a few tenths short, which is an audible echo beside the
          // master, so close a small gap by playing up to 10% fast or slow.
          video.playbackRate = Math.abs(drift) < 0.05 ? 1 : 1 + Math.max(-0.1, Math.min(0.1, drift / 2));
        }
      }
    }
  });
}

const handleSocketRecovery = () => {
  // A socket may disconnect if the tab is backgrounded for a while.
  // Reconnect when the tab becomes visible again, but do not set the listeners
  // up again: io() multiplexes, so it hands back this same socket, and a second
  // setupSocketEvents() would leave every event handled twice over.
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === 'visible') {
      autoplayConfirmed && loadNowPlaying();
      if (!socket.connected) socket.connect();
    }
  });
}

const UI_SCALE_TARGETS = [
  // The logo and session name scale as one column: scaled apart, each grows
  // about its own centre and the two overlap.
  { selector: '#logo-container > div', origin: null },
  { selector: '#top-container', origin: 'top right' },
  { selector: '#ap-container', origin: 'top left' },
  { selector: '#qr-code', origin: 'bottom left' },
  { selector: '#up-next', origin: 'bottom right' },
  { selector: '#dvd', origin: null },
  { selector: '#your-score-text', origin: null },
  { selector: '#score-number-text', origin: null },
  { selector: '#score-review-text', origin: null },
  { selector: '#splash-notification', origin: 'top left' },
  { selector: '#clock', origin: 'top left' },
];

// ?scale= overrides the stored preference for this screen only, so a second
// display of a different size can differ from the TV.
const urlUIScale = parseFloat(new URLSearchParams(window.location.search).get('scale'));

const effectiveUIScale = () => isNaN(urlUIScale) ? PikaraokeConfig.splashScale : urlUIScale;

const setScaleTransform = (el, origin) => {
  el.style.transform = uiScale ? `scale(${uiScale})` : '';
  el.style.transformOrigin = uiScale && origin ? origin : '';
}

// The canvas SubtitlesOctopus creates beside the video, if a song has subtitles.
const scaleSubtitleCanvas = () => {
  const canvas = getVideoPlayer().parentNode.querySelector('canvas');
  if (canvas) setScaleTransform(canvas, 'bottom center');
}

const applyUIScale = (scale) => {
  // At 1 the transform is cleared, not set to scale(1): any transform starts a
  // new stacking context, so an unscaled screen would not render as it did.
  uiScale = scale > 0 && scale !== 1 ? scale : null;
  UI_SCALE_TARGETS.forEach(({ selector, origin }) => {
    const el = document.querySelector(selector);
    if (el) setScaleTransform(el, origin);
  });
  scaleSubtitleCanvas();
}

// Document ready procedures

$(function () {
  // Setup various features and listeners
  // Loading starts now, alongside the autoplay probe, so the reveal waits only for the slowest piece.
  // The playlist comes first: the opening track is one of the things to preload.
  const playlistLoaded = setupBackgroundMusicPlayer();
  splashAssetsReady = Promise.resolve(playlistLoaded).catch(() => {}).then(prepareSplashEntrance);
  applyUIScale(effectiveUIScale());
  if (PikaraokeConfig.showSplashClock) startClock();
  setupScreensaver();
  setupOverlayMenus();
  setupVideoPlayer();

  // Handle browser compatibility
  handleUnsupportedBrowser();
  testAutoplayCapability();
});


// Setup sockets and recovery outside of document ready to prevent race conditions
setupSocketEvents();
handleSocketRecovery();

// Fallback: if socket connected before listeners were attached, register now
if (socket.connected) {
  console.log('Socket already connected, registering splash...');
  socket.emit("register_splash");
}

// Test exports. In the browser this is a no-op: `module` is not defined
// there. Under the test runner's CommonJS load, the functions and the
// module state become importable.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    isMediaPlaying, formatTime, parsePreferenceValue,
    handleNowPlayingUpdate, endSong, flashNotification,
    applyPreferenceUpdate, applyPreferencesReset,
    applyUIScale, effectiveUIScale,
    shouldBackgroundMediaPlay, getNextBgMusicSong,
    PREFERENCE_EFFECTS,
    // The let-bound module state, so tests read and write the same
    // storage the code uses, not a copy.
    get state() {
      return {
        get isMaster() { return isMaster; },
        set isMaster(v) { isMaster = v; },
        get currentPlaybackId() { return currentPlaybackId; },
        set currentPlaybackId(v) { currentPlaybackId = v; },
        get currentVideoUrl() { return currentVideoUrl; },
        set currentVideoUrl(v) { currentVideoUrl = v; },
        get currentSubtitleUrl() { return currentSubtitleUrl; },
        set currentSubtitleUrl(v) { currentSubtitleUrl = v; },
        get octopusInstance() { return octopusInstance; },
        set octopusInstance(v) { octopusInstance = v; },
        get nowPlaying() { return nowPlaying; },
        set nowPlaying(v) { nowPlaying = v; },
        get autoplayConfirmed() { return autoplayConfirmed; },
        set autoplayConfirmed(v) { autoplayConfirmed = v; },
        get bgPlaylist() { return bg_playlist; },
        set bgPlaylist(v) { bg_playlist = v; },
      };
    },
  };
}
