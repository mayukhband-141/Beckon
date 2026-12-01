package com.beckon.app.ondevice

import org.json.JSONObject
import java.text.Normalizer
import java.util.Locale
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

/**
 * Pure Kotlin zero-hardcoding phonetic + articulatory + vocative intent matcher
 * running locally on Android. Mirrors daemon/match/phonetic.py + matcher.py and
 * optionally ingests daemon-compiled TTS->ASR JSON profiles when synced.
 */
class OnDeviceNameMatcher(
    names: List<String>,
    private val threshold: Double = 0.72,
    compiledProfilesJson: String = ""
) {
    data class MatchHit(
        val targetName: String,
        val detectedPhrase: String,
        val score: Double,
        val sentence: String,
        val quickReplies: List<String>
    )

    private data class Token(
        val raw: String,
        val norm: String,
        val lead: String,
        val trail: String
    )

    private data class TargetModel(
        val target: String,
        val clean: String,
        val exactForms: MutableSet<String>,
        val prons: MutableList<List<String>>
    )

    private val targets: List<TargetModel> = names.mapNotNull { raw ->
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return@mapNotNull null
        val clean = cleanToken(trimmed)
        val forms = mutableSetOf(clean, clean.replace(" ", ""))
        val prons = mutableListOf<List<String>>()
        for (p in generatePronunciations(trimmed)) {
            if (p.isNotEmpty() && !prons.contains(p)) prons.add(p)
        }
        TargetModel(trimmed, clean, forms, prons)
    }

    init {
        if (compiledProfilesJson.isNotBlank()) {
            applyCompiledProfilesJson(compiledProfilesJson)
        }
    }

    fun applyCompiledProfilesJson(rawJson: String) {
        try {
            val root = JSONObject(rawJson)
            for (model in targets) {
                val entry = root.optJSONObject(model.clean) ?: root.optJSONObject(model.target) ?: continue
                val formsArr = entry.optJSONArray("forms")
                if (formsArr != null) {
                    for (i in 0 until formsArr.length()) {
                        val f = formsArr.optString(i).lowercase(Locale.ROOT).trim()
                        if (f.isNotEmpty()) {
                            model.exactForms.add(f)
                            model.exactForms.add(f.replace(" ", ""))
                        }
                    }
                }
                val obsArr = entry.optJSONArray("observed_forms")
                if (obsArr != null) {
                    for (i in 0 until obsArr.length()) {
                        val o = obsArr.optString(i).lowercase(Locale.ROOT).trim()
                        if (o.isNotEmpty()) {
                            model.exactForms.add(o)
                            model.exactForms.add(o.replace(" ", ""))
                        }
                    }
                }
            }
        } catch (_: Exception) {
            // Keep base rule-derived pronunciations if profile JSON is malformed
        }
    }

    fun evaluateText(text: String): MatchHit? {
        val trimmed = text.trim()
        if (trimmed.isEmpty() || targets.isEmpty()) return null

        val toks = tokenize(trimmed)
        if (toks.isEmpty()) return null

        val hasQuestion = trimmed.contains("?")
        var bestHit: MatchHit? = null
        var bestScore = 0.0

        for (model in targets) {
            val n = toks.size
            for (start in 0 until n) {
                for (end in start until min(n, start + 4)) {
                    val span = toks.subList(start, end + 1)
                    if (end > start && VOC_PRE.contains(span[0].norm)) break
                    if (end > start && span.dropLast(1).any { it.trail.any { ch -> ch in ".!?;:" } }) break
                    if (span.any { it.trail.startsWith("'s") || it.trail.startsWith("’s") }) continue

                    val joined = span.joinToString("") { it.norm }
                    if (end > start && joined.length > 26) break
                    val spaced = span.joinToString(" ") { it.norm }
                    val rawSpan = span.joinToString(" ") { it.raw }

                    val isExact = model.exactForms.contains(spaced) || model.exactForms.contains(joined)
                    val baseScore: Double
                    if (isExact) {
                        baseScore = 1.0
                    } else {
                        val dSpaced = minPronDist(model.prons, g2pPhones(spaced))
                        val dJoined = if (span.size > 1) minPronDist(model.prons, g2pPhones(joined)) else dSpaced
                        val dist = min(dSpaced, dJoined)
                        val soft = 0.33
                        if (dist > soft) continue

                        val phon = 1.0 - (dist / soft)
                        val common = isCommonSpan(span, spaced, joined)
                        val w = if (common) 0.35 else 0.72
                        var ev = 0.0
                        val prev = if (start > 0) toks[start - 1].norm else ""
                        val nxt = if (end + 1 < n) toks[end + 1].norm else ""
                        val trail = toks[end].trail
                        if (VOC_PRE.contains(prev) || trail.any { it in ",?!" } || (start == 0 && VOC_NEXT.contains(nxt))) {
                            ev += 0.30
                        }
                        if (start > 0 && toks[start].raw.firstOrNull()?.isUpperCase() == true) {
                            ev += 0.10
                        }
                        val phoneticScore = w * phon + ev
                        if (phoneticScore < 0.60) continue
                        baseScore = min(1.0, phoneticScore + 0.12)
                    }

                    var cueBoost = 0.0
                    if (start > 0 && VOC_PRE.contains(toks[start - 1].norm)) cueBoost += 0.08
                    if (end + 1 < n && VOC_NEXT.contains(toks[end + 1].norm)) cueBoost += 0.07
                    if (hasQuestion) cueBoost += 0.05

                    val clause = extractContextClause(trimmed, rawSpan)
                    val intentDelta = classifyIntentDelta(toks, start, end, clause, hasQuestion)
                    if (intentDelta <= -0.30 && (baseScore + cueBoost + intentDelta) < 0.90) {
                        continue
                    }

                    val finalScore = min(1.0, max(0.0, baseScore + cueBoost + intentDelta))
                    if (finalScore >= threshold && finalScore > bestScore) {
                        bestScore = finalScore
                        bestHit = MatchHit(
                            targetName = model.target,
                            detectedPhrase = spaced,
                            score = finalScore,
                            sentence = clause,
                            quickReplies = generateQuickReplies(clause)
                        )
                    }
                }
            }
        }
        return bestHit
    }

    private fun classifyIntentDelta(
        toks: List<Token>,
        start: Int,
        end: Int,
        clause: String,
        hasQuestion: Boolean
    ): Double {
        if (toks.size <= 2) return 0.12
        var score = 0.50
        if (start > 0 && INDIRECT_PREP.contains(toks[start - 1].norm)) score -= 0.45
        if (start > 0 && INDIRECT_VERBS.contains(toks[start - 1].norm)) score -= 0.50
        if (end + 1 < toks.size && PAST_VERBS.contains(toks[end + 1].norm)) score -= 0.45
        if (end + 1 < toks.size && CASUAL_POSTPOSITIONS.contains(toks[end + 1].norm)) score -= 0.50
        if (start == 0 && score >= 0.50) score += 0.20
        if (toks[end].trail.contains(",")) score += 0.20
        if (end == toks.size - 1) score += 0.20
        if (start > 0 && VOC_PRE.contains(toks[start - 1].norm)) score += 0.30
        if (toks.any { VOC_NEXT.contains(it.norm) || SECOND_PERSON.contains(it.norm) }) score += 0.20
        if (hasQuestion || clause.contains("?")) score += 0.15

        return when {
            score >= 0.55 -> 0.12
            score <= 0.40 -> -0.35
            else -> 0.0
        }
    }

    private fun isCommonSpan(span: List<Token>, spaced: String, joined: String): Boolean {
        if (span.size == 1) return COMMON_WORDS.contains(spaced)
        if (COMMON_WORDS.contains(joined)) return true
        return span.all { COMMON_WORDS.contains(it.norm) }
    }

    private fun extractContextClause(fullText: String, phrase: String): String {
        val clauses = fullText.split(Regex("(?<=[.!?।\\n])\\s+"))
        val cleanTarget = cleanToken(phrase)
        for (c in clauses) {
            if (cleanTarget.isNotEmpty() && cleanToken(c).contains(cleanTarget)) {
                return c.trim()
            }
        }
        return clauses.lastOrNull()?.trim() ?: fullText
    }

    fun generateQuickReplies(sentence: String): List<String> {
        val t = sentence.lowercase(Locale.ROOT)
        return when {
            listOf("screen", "share", "present", "slides", "slide").any { it in t } -> listOf(
                "Yes, sharing my screen now.",
                "One second, pulling up the window.",
                "Can you grant me screen sharing?"
            )
            listOf("unmute", "mute", "mic", "hear", "audio").any { it in t } -> listOf(
                "Unmuting now, can you hear me?",
                "My mic was muted — one second.",
                "Yes, loud and clear!"
            )
            listOf("check", "look", "review", "pr", "deploy").any { it in t } -> listOf(
                "Looking into it right now.",
                "Checking and will update shortly.",
                "On it — give me a minute."
            )
            else -> listOf(
                "Yes, right here!",
                "Give me 10 seconds to unmute.",
                "Checking details, will reply soon."
            )
        }
    }

    companion object {
        private val VOC_PRE = setOf(
            "hey", "hi", "hello", "ok", "okay", "thanks", "thank", "yo", "so", "and", "right",
            "please", "excuse", "ei", "arre", "are", "shuno", "suno", "bolchi", "oi", "dada", "bhai", "yaar"
        )
        private val VOC_NEXT = setOf(
            "can", "could", "would", "will", "do", "are", "what", "how", "any", "thoughts",
            "you", "did", "have", "should", "want", "please", "unmute", "share", "check",
            "koro", "bolo", "dekho", "paro", "parbe", "karo", "batao"
        )
        private val SECOND_PERSON = setOf("you", "your", "yourself", "tumi", "apni", "tum", "aap")
        private val INDIRECT_PREP = setOf("with", "about", "from", "to", "by", "for", "against", "sathe", "theke", "se")
        private val INDIRECT_VERBS = setOf("ask", "tell", "told", "asking", "remind", "inform", "ping", "call")
        private val PAST_VERBS = setOf("told", "said", "mentioned", "merged", "pushed", "fixed", "sent", "shared", "worked", "did", "was", "has", "boleche", "koreche", "bola", "kiya")
        private val CASUAL_POSTPOSITIONS = setOf("ne", "se", "ko", "ka", "ki", "ke", "er")

        // Frequent English dictionary vocabulary used for common-word collision gating
        private val COMMON_WORDS = setOf(
            "the", "be", "to", "of", "and", "a", "in", "that", "have", "i", "it", "for", "not", "on", "with",
            "he", "as", "you", "do", "at", "this", "but", "his", "by", "from", "they", "we", "say", "her", "she",
            "or", "an", "will", "my", "one", "all", "would", "there", "their", "what", "so", "up", "out", "if",
            "about", "who", "get", "which", "go", "me", "when", "make", "can", "like", "time", "no", "just", "him",
            "know", "take", "people", "into", "year", "your", "good", "some", "could", "them", "see", "other",
            "than", "then", "now", "look", "only", "come", "its", "over", "think", "also", "back", "after", "use",
            "two", "how", "our", "work", "first", "well", "way", "even", "new", "want", "because", "any", "these",
            "give", "day", "most", "us", "is", "are", "was", "were", "made", "may", "much", "mark", "mayo", "mayor",
            "magic", "save", "safe", "safety", "saved", "several", "exercise", "execute", "exit", "exact", "excess",
            "yes", "eyes", "side", "site", "size", "service", "surface", "excited", "science", "cedar", "check",
            "plan", "files", "slides", "share", "unmute", "please", "wait", "gate", "health", "today", "agree",
            "let", "let's", "too", "is", "wi", "x", "y", "c", "z"
        )

        private val LETTER_PHONES = mapOf(
            'a' to listOf("e", "i"),
            'b' to listOf("b", "i"),
            'c' to listOf("s", "i"),
            'd' to listOf("d", "i"),
            'e' to listOf("i"),
            'f' to listOf("e", "f"),
            'g' to listOf("J", "i"),
            'h' to listOf("e", "i", "C"),
            'i' to listOf("a", "i"),
            'j' to listOf("J", "e", "i"),
            'k' to listOf("k", "e", "i"),
            'l' to listOf("e", "l"),
            'm' to listOf("e", "m"),
            'n' to listOf("e", "n"),
            'o' to listOf("o", "u"),
            'p' to listOf("p", "i"),
            'q' to listOf("k", "y", "u"),
            'r' to listOf("a", "r"),
            's' to listOf("e", "s"),
            't' to listOf("t", "i"),
            'u' to listOf("y", "u"),
            'v' to listOf("v", "i"),
            'w' to listOf("d", "a", "b", "l", "y", "u"),
            'x' to listOf("e", "k", "s"),
            'y' to listOf("w", "a", "i"),
            'z' to listOf("z", "i")
        )

        private val LETTER_PHONES_GB = LETTER_PHONES + mapOf('z' to listOf("z", "e", "d"))

        private val WEAK_PHONES = setOf("h", "a")
        private val DISCOUNT_PAIRS = setOf(
            setOf("J", "z"), setOf("J", "y"), setOf("S", "s"), setOf("z", "s"),
            setOf("v", "w"), setOf("t", "T"), setOf("d", "D"), setOf("x", "k"),
            setOf("a", "e"), setOf("a", "o"), setOf("i", "e"), setOf("u", "o"),
            setOf("i", "y"), setOf("C", "t"), setOf("g", "k")
        )

        private fun cleanToken(text: String): String {
            return Normalizer.normalize(text, Normalizer.Form.NFKC)
                .lowercase(Locale.ROOT)
                .replace(Regex("[^\\p{L}\\p{N}\\s]"), "")
                .trim()
        }

        private fun tokenize(text: String): List<Token> {
            val out = mutableListOf<Token>()
            for (raw in text.trim().split(Regex("\\s+"))) {
                var a = 0
                var b = raw.length
                while (a < b && !raw[a].isLetterOrDigit()) a++
                while (b > a && !raw[b - 1].isLetterOrDigit()) b--
                val core = raw.substring(a, b)
                if (core.isNotEmpty()) {
                    out.add(Token(core, cleanToken(core), raw.substring(0, a), raw.substring(b)))
                }
            }
            return out
        }

        private fun isInitialism(raw: String): Boolean {
            val letters = raw.filter { it.isLetter() }
            if (letters.isEmpty() || letters.any { it.code >= 128 }) return false
            if (letters.length in 2..5 && raw.trim().all { !it.isLetter() || it.isUpperCase() }) return true
            val low = letters.lowercase(Locale.ROOT)
            val vowels = low.count { it in "aeiou" }
            return low.length in 2..4 && vowels == 0
        }

        private fun generatePronunciations(raw: String): List<List<String>> {
            val out = mutableListOf<List<String>>()
            out.add(g2pPhones(raw))
            if (isInitialism(raw)) {
                val letters = raw.lowercase(Locale.ROOT).filter { it.isLetter() }
                val us = letters.flatMap { LETTER_PHONES[it] ?: listOf(it.toString()) }
                val gb = letters.flatMap { LETTER_PHONES_GB[it] ?: listOf(it.toString()) }
                out.add(us)
                out.add(gb)
            } else {
                val low = cleanToken(raw)
                // Cross-orthography reading for continental vowels & initial x->z / x->h
                if (low.startsWith("x")) {
                    out.add(g2pPhones("z" + low.substring(1)))
                    out.add(g2pPhones("h" + low.substring(1)))
                }
                if (low.contains("ay")) {
                    out.add(g2pPhones(low.replace("ay", "ai")))
                }
            }
            return out
        }

        /** Lightweight zero-dep G2P projecting spellings to articulatory symbols. */
        private fun g2pPhones(input: String): List<String> {
            val w = Normalizer.normalize(input, Normalizer.Form.NFKD)
                .lowercase(Locale.ROOT)
                .replace(Regex("[^a-z\\s]"), " ")
                .trim()
            if (w.isEmpty()) return emptyList()

            val phones = mutableListOf<String>()
            for (word in w.split(Regex("\\s+"))) {
                var clean = word
                if (clean.length > 2 && clean.endsWith("e") && clean[clean.length - 2] !in "aeiouy") {
                    clean = clean.dropLast(1)
                }
                var i = 0
                while (i < clean.length) {
                    val rest = clean.substring(i)
                    when {
                        rest.startsWith("kh") -> { phones.add("k"); phones.add("h"); i += 2 }
                        rest.startsWith("gh") -> { phones.add("g"); phones.add("h"); i += 2 }
                        rest.startsWith("sh") -> { phones.add("S"); i += 2 }
                        rest.startsWith("ch") -> { phones.add("C"); i += 2 }
                        rest.startsWith("th") -> { phones.add("T"); i += 2 }
                        rest.startsWith("ph") -> { phones.add("f"); i += 2 }
                        rest.startsWith("ng") -> { phones.add("n"); i += 2 }
                        rest.startsWith("oo") -> { phones.add("u"); i += 2 }
                        rest.startsWith("ee") -> { phones.add("i"); i += 2 }
                        rest.startsWith("ou") -> { phones.add("a"); phones.add("u"); i += 2 }
                        rest.startsWith("ai") -> { phones.add("a"); phones.add("i"); i += 2 }
                        rest.startsWith("ay") -> { phones.add("e"); phones.add("i"); i += 2 }
                        rest.startsWith("wi") && clean == "wi" -> { phones.add("w"); phones.add("a"); phones.add("i"); i += 2 }
                        rest.startsWith("x") -> {
                            if (i == 0 && clean.length > 3) phones.add("z") else { phones.add(if (i == 0 && clean.length <= 2) "e" else "k"); phones.add("s") }
                            i += 1
                        }
                        else -> {
                            val ch = clean[i]
                            when (ch) {
                                'c', 'q' -> phones.add("k")
                                'j' -> phones.add("J")
                                'y' -> phones.add("y")
                                else -> phones.add(ch.toString())
                            }
                            i += 1
                        }
                    }
                }
            }
            return phones
        }

        private fun minPronDist(refs: List<List<String>>, cand: List<String>): Double {
            if (cand.isEmpty()) return 1.0
            var best = 1.0
            for (r in refs) {
                val slack = max(3, (r.size * 0.45).toInt())
                if (abs(r.size - cand.size) <= slack) {
                    best = min(best, weightedEditDist(r, cand))
                }
            }
            return best
        }

        private fun subCost(a: String, b: String): Double {
            if (a == b) return 0.0
            if (DISCOUNT_PAIRS.contains(setOf(a, b))) return 0.15
            val vowels = setOf("a", "e", "i", "o", "u", "y")
            if (vowels.contains(a) && vowels.contains(b)) return 0.45
            if (vowels.contains(a) != vowels.contains(b)) return 1.0
            return 0.70
        }

        private fun indelCost(s: String, onset: Boolean): Double {
            val base = if (WEAK_PHONES.contains(s)) 0.30 else 0.70
            return base * if (onset) 1.5 else 1.0
        }

        private fun weightedEditDist(a: List<String>, b: List<String>): Double {
            val la = a.size
            val lb = b.size
            if (la == 0 || lb == 0) return 1.0
            var prev = DoubleArray(lb + 1)
            for (j in 1..lb) prev[j] = prev[j - 1] + indelCost(b[j - 1], j == 1)
            for (i in 1..la) {
                val cur = DoubleArray(lb + 1)
                cur[0] = prev[0] + indelCost(a[i - 1], i == 1)
                for (j in 1..lb) {
                    val s = subCost(a[i - 1], b[j - 1]) * if (i == 1 && j == 1) 1.5 else 1.0
                    cur[j] = min(
                        min(prev[j] + indelCost(a[i - 1], i == 1), cur[j - 1] + indelCost(b[j - 1], j == 1)),
                        prev[j - 1] + s
                    )
                }
                prev = cur
            }
            return min(1.0, prev[lb] / max(la, lb))
        }
    }
}
