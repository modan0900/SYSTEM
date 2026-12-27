/**
 * Cloudflare Pages Functions: POST /api/ocr
 *
 * 必要な環境変数（Cloudflare Pages の Settings > Environment variables で設定）:
 * - GEMINI_API_KEY: Gemini API キー（必須・暗号化推奨）
 * - GEMINI_MODEL  : 使用するモデル名（任意・未設定時は gemini-3.5-flash-lite）
 */

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type"
};

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...CORS_HEADERS
    }
  });
}

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS_HEADERS });
}

export async function onRequestPost(context) {
  try {
    const apiKey = context.env?.GEMINI_API_KEY;
    if (!apiKey) {
      return jsonResponse(
        { error: "サーバー側に GEMINI_API_KEY が設定されていません。" },
        500
      );
    }

    let reqBody;
    try {
      reqBody = await context.request.json();
    } catch {
      return jsonResponse({ error: "リクエストJSONの形式が不正です。" }, 400);
    }

    const images = Array.isArray(reqBody?.images) ? reqBody.images : [];
    if (images.length === 0) {
      return jsonResponse({ error: "画像データが送信されていません。" }, 400);
    }

    const imageParts = images
      .filter((img) => img && typeof img.data === "string" && img.data.length > 0)
      .map((img) => ({
        inlineData: {
          mimeType: typeof img.mimeType === "string" && img.mimeType ? img.mimeType : "image/jpeg",
          data: img.data
        }
      }));

    if (imageParts.length === 0) {
      return jsonResponse({ error: "有効な画像データが見つかりませんでした。" }, 400);
    }

    const prompt = [
      "添付された英単語帳の画像から、見出し語となっている英単語リストを読み取ってください。",
      "各単語について、単語番号（記載があれば整数、なければ null）、英単語、日本語の意味、品詞（動詞/名詞/形容詞/副詞/その他）、ミニフレーズ（あれば）、フレーズ和訳（あれば）を抽出し、JSON配列のみを返してください。",
      'フォーマット: [{"no":123,"en":"word","ja":"意味","pos":"動詞","phrase":"short phrase","phraseJa":"フレーズ訳"}]'
    ].join("\n");

    const model = context.env?.GEMINI_MODEL || "gemini-3.5-flash-lite";
    const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent?key=${encodeURIComponent(apiKey)}`;

    const geminiRes = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        contents: [{ parts: [{ text: prompt }, ...imageParts] }],
        generationConfig: {
          responseMimeType: "application/json"
        }
      })
    });

    if (!geminiRes.ok) {
      const errText = await geminiRes.text();
      return jsonResponse(
        { error: `Gemini APIエラー (${geminiRes.status}): ${errText.slice(0, 200)}` },
        502
      );
    }

    const data = await geminiRes.json();
    const parts = data?.candidates?.[0]?.content?.parts || [];
    const textPart =
      parts.find((p) => !p.thought && typeof p.text === "string") ||
      parts.find((p) => typeof p.text === "string");
    const rawText = textPart?.text || "";
    const cleaned = rawText
      .replace(/^```(?:json)?\s*/i, "")
      .replace(/\s*```$/i, "")
      .trim();

    let parsed;
    try {
      parsed = JSON.parse(cleaned);
    } catch {
      return jsonResponse(
        { error: "AIの応答をJSONとして解析できませんでした。" },
        502
      );
    }

    if (!Array.isArray(parsed)) {
      return jsonResponse({ error: "単語配列を取得できませんでした。" }, 502);
    }

    const words = parsed
      .filter((item) => item && item.en && item.ja)
      .map((item) => ({
        no: Number.isFinite(Number(item.no)) && Number(item.no) >= 1 ? Math.floor(Number(item.no)) : null,
        en: String(item.en).trim(),
        ja: String(item.ja).trim(),
        pos: String(item.pos || "その他").trim(),
        phrase: String(item.phrase || "").trim(),
        phraseJa: String(item.phraseJa || "").trim()
      }));

    return jsonResponse({ words }, 200);
  } catch (err) {
    return jsonResponse(
      { error: `予期しないエラーが発生しました: ${err?.message || String(err)}` },
      500
    );
  }
}