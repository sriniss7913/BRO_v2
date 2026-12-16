
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
 = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
 = New-Object System.Drawing.Bitmap .Width, .Height
 = [System.Drawing.Graphics]::FromImage()
.CopyFromScreen(.Location, [System.Drawing.Point]::Empty, .Size)
.Save('F:\BRO\jarvis-pc\data\tmp\desktop_shot.png')
.Dispose()
.Dispose()
