; TEMPO common definitions (v0.1). Include with `.include "fw/lib/tempo.inc"`.
; --- pin space ---
.equ PIN_UIO0, 0
.equ PIN_UIO1, 1
.equ PIN_UIO2, 2
.equ PIN_UIO3, 3
.equ PIN_UIO4, 4
.equ PIN_UIO5, 5
.equ PIN_UIO6, 6
.equ PIN_UIO7, 7
.equ PIN_UO2, 10
.equ PIN_UO3, 11
.equ PIN_UO4, 12
.equ PIN_UO5, 13
.equ PIN_UO6, 14
.equ PIN_UO7, 15
.equ PIN_UI3, 19
.equ PIN_UI4, 20
.equ PIN_UI5, 21
.equ PIN_UI6, 22
.equ PIN_UI7, 23
; --- watcher conditions ---
.equ W_LOW, 0
.equ W_HIGH, 1
.equ W_RISE, 2
.equ W_FALL, 3
.equ W_EN, 0x80
; --- serializer config bit positions ---
.equ S_OUTPIN, 0
.equ S_INPIN, 5
.equ S_CLKPIN, 10
.equ S_TXEN, 1<<15
.equ S_RXEN, 1<<16
.equ S_CLKSRC_EXT, 1<<17
.equ S_CLKGEN, 1<<18
.equ S_CPOL, 1<<19
.equ S_CPHA, 1<<20
.equ S_MSB, 1<<21
.equ S_NRZ, 0<<22
.equ S_NRZI, 1<<22
.equ S_MANCH, 2<<22
.equ S_MANCHI, 3<<22
.equ S_DIFF, 1<<24
.equ S_IDLE1, 1<<25
; --- serializer status bits ---
.equ SS_RXVALID, 0
.equ SS_RXOVR, 1
.equ SS_TXBUSY, 2
.equ SS_HOLDFULL, 3
.equ SS_RUNNING, 4
.equ SS_UNDERRUN, 5
.equ SS_VIOL, 6
; --- 50 MHz timing (cycles, 24.8 fixed point for SPER) ---
.equ CLK_HZ, 50000000
.equ UART_115200, (50000000*256)/115200      ; 111,111 = 434.03 cycles/bit
.equ UART_9600, (50000000*256)/9600
.equ I2C_100K_HALF, 250                       ; half SCL period, cycles
.equ I2C_400K_HALF, 62                        ; NOT a valid 400 kHz half period: 62 clocks = 1.24 us < tLOW 1.3 us (UM10204 Table 11); i2c_master.s uses asymmetric presets (low 70 / high 55)
.equ SPI_1M, 50*256                           ; 1 MHz SCK: 50 cycles/bit
