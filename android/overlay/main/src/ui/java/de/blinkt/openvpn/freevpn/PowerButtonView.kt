/*
 * Free VPN for Android. Part of https://github.com/PoseidonDream/VPN-Poseidon
 */
package de.blinkt.openvpn.freevpn

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.util.AttributeSet
import android.view.View
import android.view.animation.LinearInterpolator
import kotlin.math.min

/** The big round on/off button. Its look follows [kind]. */
class PowerButtonView @JvmOverloads constructor(
    context: Context, attrs: AttributeSet? = null,
) : View(context, attrs) {

    enum class Kind { IDLE, BUSY, ON, ERROR }

    var kind: Kind = Kind.IDLE
        set(value) {
            if (field == value) return      // (restarting the spinner would make it jump)
            field = value
            if (value == Kind.BUSY) spinner.start() else spinner.cancel()
            contentDescription = when (value) {
                Kind.ON -> "Disconnect"
                Kind.BUSY -> "Connecting, tap to cancel"
                else -> "Connect"
            }
            invalidate()
        }

    var palette = Palette.light()
        set(value) { field = value; invalidate() }

    data class Palette(val surface: Int, val ring: Int, val icon: Int, val green: Int,
                       val amber: Int, val red: Int, val onGreen: Int) {
        companion object {
            fun light() = Palette(0xFFF3F5F9.toInt(), 0xFFC3CBD8.toInt(), 0xFF5C6878.toInt(),
                0xFF1AA550.toInt(), 0xFFE09112.toInt(), 0xFFDC3545.toInt(), 0xFFFFFFFF.toInt())
            fun dark() = Palette(0xFF1F2630.toInt(), 0xFF3D4857.toInt(), 0xFF93A0B1.toInt(),
                0xFF28B467.toInt(), 0xFFF0A732.toInt(), 0xFFEF5A67.toInt(), 0xFFFFFFFF.toInt())
        }
    }

    private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val arc = RectF()
    private var angle = 0f
    private val spinner = ValueAnimator.ofFloat(0f, 360f).apply {
        duration = 1100
        repeatCount = ValueAnimator.INFINITE
        interpolator = LinearInterpolator()
        addUpdateListener { angle = it.animatedValue as Float; invalidate() }
    }

    init {
        isClickable = true
        isFocusable = true
        contentDescription = "Connect"
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val wanted = (resources.displayMetrics.density * 168).toInt()
        val w = resolveSize(wanted, widthMeasureSpec)
        val h = resolveSize(wanted, heightMeasureSpec)
        val side = min(w, h)
        setMeasuredDimension(side, side)
    }

    override fun onDetachedFromWindow() {
        spinner.cancel()
        super.onDetachedFromWindow()
    }

    override fun onDraw(canvas: Canvas) {
        val cx = width / 2f
        val cy = height / 2f
        val outer = min(width, height) / 2f
        val r = outer * 0.70f
        val p = palette
        paint.shader = null

        // A soft glow when connected (green) or after an error (red).
        val glow = when (kind) { Kind.ON -> p.green; Kind.ERROR -> p.red; else -> 0 }
        if (glow != 0) {
            paint.style = Paint.Style.FILL
            paint.shader = RadialGradient(cx, cy, outer, intArrayOf(withAlpha(glow, 110), withAlpha(glow, 0)),
                floatArrayOf(r / outer, 1f), Shader.TileMode.CLAMP)
            canvas.drawCircle(cx, cy, outer, paint)
            paint.shader = null
        }

        val stroke = r * 0.05f
        paint.style = Paint.Style.FILL
        if (kind == Kind.ON) {
            paint.color = p.green
            canvas.drawCircle(cx, cy, r, paint)
        } else {
            paint.color = p.surface
            canvas.drawCircle(cx, cy, r, paint)
            paint.style = Paint.Style.STROKE
            paint.strokeWidth = stroke
            paint.color = if (kind == Kind.ERROR) p.red else p.ring
            canvas.drawCircle(cx, cy, r - stroke / 2, paint)
        }

        // The power symbol: a ring with a gap at the top, and a bar through the gap.
        val iconColor = when (kind) { Kind.ON -> p.onGreen; Kind.BUSY -> p.amber; Kind.ERROR -> p.red; else -> p.icon }
        val ri = r * 0.38f
        paint.style = Paint.Style.STROKE
        paint.strokeCap = Paint.Cap.ROUND
        paint.strokeWidth = ri * 0.30f
        paint.color = iconColor
        arc.set(cx - ri, cy - ri, cx + ri, cy + ri)
        canvas.drawArc(arc, -50f, 280f, false, paint)
        canvas.drawLine(cx, cy - ri * 1.22f, cx, cy - ri * 0.18f, paint)

        // While connecting: an amber arc going round the button.
        if (kind == Kind.BUSY) {
            val orbit = r + (outer - r) * 0.45f
            arc.set(cx - orbit, cy - orbit, cx + orbit, cy + orbit)
            paint.strokeWidth = stroke * 1.4f
            paint.color = p.amber
            canvas.drawArc(arc, angle - 90f, 100f, false, paint)
        }
    }

    private fun withAlpha(color: Int, alpha: Int): Int = (color and 0x00FFFFFF) or (alpha shl 24)
}
