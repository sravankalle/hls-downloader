$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
$session.UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
Invoke-WebRequest -UseBasicParsing -Uri "https://wfbrcpgcgcwjrqh.groovy.monster/stream/A2V1AmHlZmIuMzR0BTD2LGHmLzZjMJAuLmR2MGMxMQHkAwxmL2Z1LJIxBGEvZzZ5MGOvBQxkAwWvMwOyMGx0ZF5GFmOmFHqvrTZjnJSZDJIVIKEVoJIEYxyYDIqQJHSuoQMgZwETrHEzGJWKFabgMxIIEzEHA2uwpyIzZaI6HKHgEJ4kqQtjYHkSqT5EM0yOLacFLJSeqF0/AmMxBQSvBQD2ZGL0ZzRkAQH5AGtlBTR3ZmD1ZTSzLGuwMQIvMGWuMGV1BGR0ZJMzMGuxMGL5AJRkATL1L2DjAv5BoRqFowIRMmOJrUEurIILDxyAZRk3YyIVrRcuK21kLIuFEwMzG3qSqISWMap/MzL1Z2L2BQH2ATAxA2R1BGZ0ZwN1AGxlL2L5BQN3LzH1L2LkZJRlBQL2ATV2AGN2MJL3BTV2ZGtkLGN3AJH0ZP5nJxt3omD4pac2nKqkZISgGRujGJWOYwEsnKEPMHqHIIEmAQEABUAmAJEzo2g0E1EhpH9QEzSAHTpjpIqMnIOvYKcTK3N1IxMSrT5CLauSM2cRJwqiETZ" `
-WebSession $session `
-Headers @{
"authority"="wfbrcpgcgcwjrqh.groovy.monster"
  "method"="GET"
  "path"="/stream/A2V1AmHlZmIuMzR0BTD2LGHmLzZjMJAuLmR2MGMxMQHkAwxmL2Z1LJIxBGEvZzZ5MGOvBQxkAwWvMwOyMGx0ZF5GFmOmFHqvrTZjnJSZDJIVIKEVoJIEYxyYDIqQJHSuoQMgZwETrHEzGJWKFabgMxIIEzEHA2uwpyIzZaI6HKHgEJ4kqQtjYHkSqT5EM0yOLacFLJSeqF0/AmMxBQSvBQD2ZGL0ZzRkAQH5AGtlBTR3ZmD1ZTSzLGuwMQIvMGWuMGV1BGR0ZJMzMGuxMGL5AJRkATL1L2DjAv5BoRqFowIRMmOJrUEurIILDxyAZRk3YyIVrRcuK21kLIuFEwMzG3qSqISWMap/MzL1Z2L2BQH2ATAxA2R1BGZ0ZwN1AGxlL2L5BQN3LzH1L2LkZJRlBQL2ATV2AGN2MJL3BTV2ZGtkLGN3AJH0ZP5nJxt3omD4pac2nKqkZISgGRujGJWOYwEsnKEPMHqHIIEmAQEABUAmAJEzo2g0E1EhpH9QEzSAHTpjpIqMnIOvYKcTK3N1IxMSrT5CLauSM2cRJwqiETZ"
  "scheme"="https"
  "accept"="*/*"
  "accept-encoding"="identity"
  "accept-language"="en-US,en;q=0.9,el-CY;q=0.8,el;q=0.7"
  "origin"="https://argon.razorshell.space"
  "priority"="u=1, i"
  "referer"="https://argon.razorshell.space/"
  "sec-ch-ua"="`"Not=A?Brand`";v=`"99`", `"Google Chrome`";v=`"151`", `"Chromium`";v=`"151`""
  "sec-ch-ua-mobile"="?0"
  "sec-ch-ua-platform"="`"Windows`""
  "sec-fetch-dest"="empty"
  "sec-fetch-mode"="cors"
  "sec-fetch-site"="cross-site"
} -OutFile test.mp4