function getScoreData(scoreValue) {
  function randomPhrase(phrases) {
    return phrases[Math.floor(Math.random() * phrases.length)];
  }

  if (scoreValue < 30) {
    return { applause: "applause-l.mp3", review: randomPhrase(scoreReviews.low) };
  } else if (scoreValue < 60) {
    return { applause: "applause-m.mp3", review: randomPhrase(scoreReviews.mid) };
  } else {
    return { applause: "applause-h.mp3", review: randomPhrase(scoreReviews.high) };
  }
}

function getScoreValue() {
  const random = Math.random();
  const bias = 2; // adjust this value to control the bias
  const scoreValue = Math.pow(random, 1 / bias) * 99;
  return Math.floor(scoreValue);
}

async function showFinalScoreWithAudio(
  scoreTextElement,
  scoreValue,
  scoreReviewElement,
  scoreData,
  applauseElement
) {
  scoreTextElement.text(String(scoreValue).padStart(2, "0"));
  scoreReviewElement.text(scoreData.review);
  launchFireworkShow(scoreValue);
  // The song's end report waits behind this, so applause that never plays or
  // never finishes must not hold the score screen open. The clips run under 8s.
  const applauseTimeout = 10000;
  return new Promise((resolve) => {
    applauseElement.onended = resolve;
    setTimeout(resolve, applauseTimeout);
    applauseElement.play().catch((e) => console.log("Applause blocked", e));
  });
}

async function rotateScore(scoreTextElement, duration) {
  const interval = 100;
  const startTime = performance.now();

  while (true) {
    const elapsed = performance.now() - startTime;

    if (elapsed >= duration) break;

    const randomScore = String(Math.floor(Math.random() * 99) + 1).padStart(
      2,
      "0"
    );
    scoreTextElement.text(randomScore);

    const nextUpdate = interval - (performance.now() - (startTime + elapsed));
    await new Promise((resolve) =>
      setTimeout(resolve, Math.max(0, nextUpdate))
    );
  }
}

async function fetchFinalizedScore() {
  if (typeof PikaraokeConfig === "undefined" || !PikaraokeConfig.finalizeScoreUrl) {
    return null;
  }
  try {
    const r = await fetch(PikaraokeConfig.finalizeScoreUrl, { method: "POST" });
    if (!r.ok) return null;
    const data = await r.json();
    if (typeof data.total_score === "number") return data;
  } catch (_e) {
    // Fallback to classic score when offline or running isolated tests
  }
  return null;
}

function renderScoreBreakdown(finalData) {
  const breakdownEl = $("#score-breakdown-text");
  if (!breakdownEl.length) return;
  if (!finalData) {
    breakdownEl.html("");
    return;
  }
  const pills = [];
  if (finalData.grade) {
    pills.push(`<span class="score-pill">🏆 Conceito ${finalData.grade}</span>`);
  }
  if (finalData.used_mic && finalData.mic_score !== null && finalData.mic_score !== undefined) {
    pills.push(`<span class="score-pill">🎤 Microfone: ${finalData.mic_score}</span>`);
  }
  // Stars and reactions only change the score in Party mode.
  const partyMode = finalData.mode === "party";
  if (partyMode && finalData.audience_score !== null && finalData.audience_score !== undefined) {
    pills.push(`<span class="score-pill">⭐ Plateia: ${finalData.audience_score} (${finalData.votes_count})</span>`);
  }
  if (partyMode && finalData.reaction_bonus) {
    const sign = finalData.reaction_bonus > 0 ? "+" : "";
    pills.push(`<span class="score-pill">🔥 Reações: ${sign}${finalData.reaction_bonus}</span>`);
  }
  breakdownEl.html(pills.join(""));
}

// Two or more singers: one card each, with a count-up like the single score.
function multiScoreHtml(singers, partyMode) {
  const esc = (t) => $("<div>").text(t).html();
  return singers
    .map((sg, i) => {
      const bits = [];
      if (sg.mic_score !== null && sg.mic_score !== undefined) bits.push(`🎤 ${sg.mic_score}`);
      if (partyMode && sg.audience_score !== null && sg.audience_score !== undefined) bits.push(`⭐ ${sg.audience_score}`);
      if (partyMode && sg.reaction_bonus) bits.push(`🔥 ${sg.reaction_bonus > 0 ? "+" : ""}${sg.reaction_bonus}`);
      return (
        `<div class="sm-card${i === 0 ? " is-winner" : ""}">` +
        `<div class="sm-name">${i === 0 ? "👑 " : ""}${esc(sg.name)}</div>` +
        `<div class="sm-val">00</div>` +
        `<div class="sm-detail">${bits.join(" · ")}</div></div>`
      );
    })
    .join("");
}

async function startMultiScore(finalData, staticPath) {
  const singers = finalData.singers;
  const scoreElement = $("#score");
  const multi = $("#score-multi");
  const reviewEl = $("#score-review-text");
  $("#score-number-text").text("");
  multi.html(multiScoreHtml(singers, finalData.mode === "party")).css("display", "flex");

  const best = singers[0].total_score;
  const scoreData = getScoreData(best);
  const drums = new Audio(staticPath + "sounds/score-drums.mp3");
  const applause = new Audio(staticPath + "sounds/" + scoreData.applause);

  scoreElement.show();
  drums.volume = 0.3;
  drums.play();

  const vals = multi.find(".sm-val");
  const start = performance.now();
  while (performance.now() - start < 4100) {
    vals.each(function () {
      $(this).text(String(Math.floor(Math.random() * 99) + 1).padStart(2, "0"));
    });
    await new Promise((r) => setTimeout(r, 100));
  }
  vals.each(function (i) {
    $(this).text(String(singers[i].total_score).padStart(2, "0"));
  });
  reviewEl.text(scoreData.review);
  launchFireworkShow(best);
  await new Promise((resolve) => {
    applause.onended = resolve;
    setTimeout(resolve, 10000);
    applause.play().catch((e) => console.log("Applause blocked", e));
  });
  reviewEl.text("");
  multi.hide().html("");
  scoreElement.hide();
}

async function startScore(staticPath) {
  try {
    const r = await fetch(PikaraokeConfig.scorePhrasesUrl);
    scoreReviews = await r.json();
  } catch (_e) {
    // Network failure: keep the last successfully fetched phrases
  }

  const scoreElement = $("#score");
  const scoreTextElement = $("#score-number-text");
  const scoreReviewElement = $("#score-review-text");
  const breakdownElement = $("#score-breakdown-text");
  if (breakdownElement.length) breakdownElement.html("");

  const finalData = await fetchFinalizedScore();
  if (finalData && finalData.multi && Array.isArray(finalData.singers) && finalData.singers.length >= 2) {
    return startMultiScore(finalData, staticPath);
  }
  $("#score-multi").hide().html("");
  const scoreValue = finalData ? finalData.total_score : getScoreValue();
  const scoreData = getScoreData(scoreValue);

  const drums = new Audio(staticPath + "sounds/score-drums.mp3");
  // Pre-create applause audio NOW to capture the user activation window
  // Mobile Safari only allows audio.play() within a brief window after user events
  const applause = new Audio(staticPath + "sounds/" + scoreData.applause);

  scoreElement.show();
  drums.volume = 0.3;
  drums.play();
  const drumDuration = 4100;

  await rotateScore(scoreTextElement, drumDuration);
  renderScoreBreakdown(finalData);
  await showFinalScoreWithAudio(
    scoreTextElement,
    scoreValue,
    scoreReviewElement,
    scoreData,
    applause
  );
  scoreReviewElement.text("");
  if (breakdownElement.length) breakdownElement.html("");
  scoreElement.hide();
}
