package com.example.bro.accessibility

import org.json.JSONObject
import java.time.Instant

object TransactionParser {
    private val financeTriggerRe = Regex(
        """\b(debited|credited|paid\s+to|paid|received\s+from|received|sent\s+via\s+upi|spent|withdrawn|upi\s+ref|utr|a/c|acct)\b""",
        RegexOption.IGNORE_CASE
    )
    private val currencyRe = Regex(
        """(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)""",
        RegexOption.IGNORE_CASE
    )
    private val creditRe = Regex(
        """\b(credited|received\s+from|received|deposited|refund(?:ed)?|cashback)\b""",
        RegexOption.IGNORE_CASE
    )
    private val debitRe = Regex(
        """\b(debited|paid\s+to|paid|sent\s+to|sent\s+via\s+upi|spent|withdrawn|transferred\s+to)\b""",
        RegexOption.IGNORE_CASE
    )
    private val utrRe = Regex(
        """(?:upi\s*ref(?:\s*no\.?)?|utr|ref(?:\s*no\.?)?)[:#\s-]*([0-9]{12})\b|\b([0-9]{12})\b""",
        RegexOption.IGNORE_CASE
    )
    private val acctRe = Regex(
        """(?:a/c|acct|account|card)\s*(?:no\.?|ending|with|xx+|\*+)?\s*[x*]*([0-9]{4})\b""",
        RegexOption.IGNORE_CASE
    )
    private val merchantRe = Regex(
        """(?:paid\s+to|sent\s+to|received\s+from|transferred\s+to|at|to|from)\s+([A-Za-z0-9@._&\-\s]{2,45}?)(?:\s+(?:via|using|on|for|ref|utr|upi|a/c|acct|rs\.?|inr|₹|\d{2}[-/])|$)""",
        RegexOption.IGNORE_CASE
    )

    private val knownFinancePkgs = setOf(
        "com.google.android.apps.nbu.paisa.user",
        "com.phonepe.app",
        "net.one97.paytm",
        "in.org.npci.upiapp",
        "com.dreamplug.androidapp",
        "com.csam.icici.bank.imobile",
        "com.snapwork.hdfc",
        "com.sbi.lotusintouch",
        "com.axis.mobile",
        "com.msf.kbank.mobile"
    )

    fun parseIndianTransaction(
        title: String,
        text: String,
        packageName: String,
        timestampMs: Long
    ): JSONObject? {
        val combined = "$title $text".trim()
        if (combined.length < 8) return null
        val isKnownPkg = packageName in knownFinancePkgs ||
            packageName.contains("sms", ignoreCase = true) ||
            packageName.contains("messaging", ignoreCase = true) ||
            packageName.contains("mms", ignoreCase = true)

        if (!isKnownPkg && !financeTriggerRe.containsMatchIn(combined)) return null
        if (!financeTriggerRe.containsMatchIn(combined)) return null

        val amtMatch = currencyRe.find(combined) ?: return null
        val amount = amtMatch.groupValues[1].replace(",", "").toDoubleOrNull() ?: return null
        if (amount <= 0.0) return null

        val direction = when {
            creditRe.containsMatchIn(combined) && !debitRe.containsMatchIn(combined) -> "credit"
            else -> "debit"
        }

        val utrMatch = utrRe.find(combined)
        val upiRef = utrMatch?.let { m ->
            m.groupValues[1].ifBlank { m.groupValues[2] }
        }.orEmpty()

        val acctLast4 = acctRe.find(combined)?.groupValues?.getOrNull(1).orEmpty()

        val rawMerch = merchantRe.find(combined)?.groupValues?.getOrNull(1)?.trim().orEmpty()
        val merchant = rawMerch
            .ifBlank { title.take(60) }
            .replace(Regex("""\s+"""), " ")
            .trim()
            .take(80)

        val low = combined.lowercase()
        val paymentMethod = when {
            low.contains("upi") || low.contains("@") || packageName in knownFinancePkgs -> "UPI"
            low.contains("card") || low.contains("pos") -> "Card"
            else -> "Bank"
        }

        val isoTs = runCatching { Instant.ofEpochMilli(timestampMs).toString() }
            .getOrElse { Instant.now().toString() }

        return JSONObject().apply {
            put("direction", direction)
            put("amount", amount)
            put("currency", "INR")
            put("merchant", merchant)
            put("payment_method", paymentMethod)
            put("upi_ref", upiRef)
            put("account_last4", acctLast4)
            put("source_app", packageName)
            put("raw_snippet", combined.take(300))
            put("timestamp", isoTs)
        }
    }
}
