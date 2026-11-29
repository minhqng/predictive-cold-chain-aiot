/* Fault injection into the wire transport; uses the real probe reader/map. */
#include <assert.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "cg_ds18b20.h"
#include "cg_onewire.h"
#include "cg_log.h"

typedef struct { bool present; uint8_t sp[9]; } packet_t;
static packet_t packets[10];
static unsigned packet_count, resets, reads, converts, log_count;
static unsigned scenarios;
static char logs[12][256];

uint8_t cg_onewire_crc8(const uint8_t *bytes, int len)
{
    uint8_t crc=0;
    for (int i=0;i<len;i++) {
        uint8_t v=bytes[i];
        for(int j=0;j<8;j++) { uint8_t bit=(crc^v)&1u; crc>>=1; if(bit)crc^=0x8Cu; v>>=1; }
    }
    return crc;
}
void cg_onewire_init(int pin) { assert(pin==33); }
bool cg_onewire_reset(void) { assert(resets<packet_count); return packets[resets++].present; }
void cg_onewire_write_byte(uint8_t v) { if(v==0x44)converts++; }
void cg_onewire_write_bytes(const uint8_t *v,int len) { assert(v && len==8); }
void cg_onewire_read_bytes(uint8_t *out,int len)
{ assert(len==9 && resets>0 && packets[resets-1].present); reads++;memcpy(out,packets[resets-1].sp,9); }
void cg_log_line(const char *fmt,...)
{
    assert(log_count<12);va_list args;va_start(args,fmt);
    int n=vsnprintf(logs[log_count++],256,fmt,args);va_end(args);assert(n>0 && n<256);
}
void cg_log_error(const char *fmt,...) { (void)fmt; }
const char *cg_log_rom_hex(const uint8_t rom[8],char out[17])
{ for(unsigned i=0;i<8;i++)snprintf(out+i*2,3,"%02X",(unsigned)rom[i]);return out; }
void cg_log_rom(const char *role,const uint8_t rom[8],bool present,const char *status)
{(void)role;(void)rom;(void)present;(void)status;}
void cg_log_rom_summary(int required,int known) {(void)required;(void)known;}

static void scenario(unsigned count)
{
    scenarios++;
    memset(packets,0,sizeof(packets));memset(logs,0,sizeof(logs));
    resets=reads=converts=log_count=0;packet_count=count;
    for(unsigned i=0;i<count;i++) {
        packets[i].present=true;
        const uint8_t good[9]={0x40,0x01,0x4B,0x46,0x7F,0xFF,0x0C,0x10,0};
        memcpy(packets[i].sp,good,9);packets[i].sp[8]=cg_onewire_crc8(packets[i].sp,8);
    }
}
static void bad_crc(unsigned i) { packets[i].sp[0]^=1; }
static void raw_temp(unsigned i,uint16_t raw)
{ packets[i].sp[0]=(uint8_t)raw;packets[i].sp[1]=(uint8_t)(raw>>8);packets[i].sp[8]=cg_onewire_crc8(packets[i].sp,8); }

int main(void)
{
    cg_probe_t p={.valid=true,.celsius=99,.fail_count=2};
    const uint8_t crc_vector[8]={0x50,0x05,0x4B,0x46,0x7F,0xFF,0x0C,0x10};
    assert(cg_onewire_crc8(crc_vector,8)==0x1C);

    scenario(2);bad_crc(0);cg_ds18b20_read_probe(CG_ROLE_T3,&p);
    assert(p.valid && p.celsius==20.0f && p.fail_count==0 && resets==2 && reads==2 && converts==0);
    assert(strstr(logs[0],"status=CRC_FAIL outcome=RETRY") && strstr(logs[0],"attempt=1/3"));
    assert(strstr(logs[1],"status=OK outcome=RECOVERED") && strstr(logs[1],"role=T3"));
    assert(strstr(logs[0],"sp=") && strstr(logs[0],"crc_calc=") && strstr(logs[0],"crc_rx="));

    scenario(3);bad_crc(0);bad_crc(1);cg_ds18b20_read_probe(CG_ROLE_SPARE,&p);
    assert(p.valid && resets==3 && reads==3 && converts==0);
    assert(strstr(logs[2],"role=SPARE") && strstr(logs[2],"attempt=3/3"));

    scenario(2);packets[0].present=false;cg_ds18b20_read_probe(CG_ROLE_T3,&p);
    assert(p.valid && resets==2 && reads==1);
    assert(strstr(logs[0],"status=NO_PRESENCE outcome=RETRY sp=UNREAD crc_calc=UNREAD crc_rx=UNREAD"));

    scenario(3);bad_crc(0);bad_crc(1);bad_crc(2);p.fail_count=2;cg_ds18b20_read_probe(CG_ROLE_T3,&p);
    assert(!p.valid && p.status==CG_READ_CRC_FAIL && p.fail_count==3 && resets==3);
    assert(strstr(logs[2],"attempt=3/3 status=CRC_FAIL outcome=INVALID"));

    scenario(3);for(unsigned i=0;i<3;i++)packets[i].present=false;
    p.fail_count=0;cg_ds18b20_read_probe(CG_ROLE_SPARE,&p);
    assert(!p.valid && !p.present && p.status==CG_READ_NO_PRESENCE && p.fail_count==1 && resets==3 && reads==0);

    scenario(1);raw_temp(0,0x0550);cg_ds18b20_read_probe(CG_ROLE_T3,&p);
    assert(!p.valid && p.status==CG_READ_POWER_ON_RESET && resets==1);
    assert(strstr(logs[0],"status=POWER_ON_RESET outcome=INVALID"));

    scenario(1);raw_temp(0,126u*16u);cg_ds18b20_read_probe(CG_ROLE_SPARE,&p);
    assert(!p.valid && p.status==CG_READ_OUT_OF_RANGE && resets==1);
    assert(strstr(logs[0],"status=OUT_OF_RANGE outcome=INVALID"));

    for(int role=CG_ROLE_T1;role<=CG_ROLE_T2;role++) {
        scenario(1);bad_crc(0);cg_ds18b20_read_probe((cg_role_t)role,&p);
        assert(!p.valid && resets==1 && strstr(logs[0],"attempt=1/1"));
        scenario(1);packets[0].present=false;cg_ds18b20_read_probe((cg_role_t)role,&p);
        assert(!p.valid && resets==1 && reads==0);
    }

    scenario(1);cg_ds18b20_read_probe(CG_ROLE_T3,&p);
    assert(p.valid && resets==1 && log_count==0);

    {
        cg_thermal_snapshot_t snap={0};
        scenario(7);bad_crc(3);bad_crc(4);
        assert(cg_ds18b20_convert_all());cg_ds18b20_read_all(&snap);
        assert(converts==1 && resets==7 && snap.quality==CG_QUALITY_VALID && snap.measurement_ok==3);
        scenario(6);bad_crc(2);bad_crc(3);bad_crc(4);
        cg_ds18b20_read_all(&snap);
        assert(!snap.probe[CG_ROLE_T3].valid && snap.quality==CG_QUALITY_DEGRADED && snap.measurement_ok==2 && converts==0);
    }
    {
        cg_thermal_snapshot_t snap={0};
        scenario(1);snap.quality=CG_QUALITY_VALID;snap.measurement_ok=3;snap.measurement_expected=0;
        for(int role=0;role<CG_ROLE_COUNT;role++){snap.probe[role].valid=true;snap.probe[role].celsius=20.0f;}
        cg_ds18b20_invalidate_conversion(&snap);
        assert(snap.quality==CG_QUALITY_INVALID && snap.measurement_ok==0 && snap.measurement_expected==3);
        for(int role=0;role<CG_ROLE_COUNT;role++){
            assert(!snap.probe[role].valid && isnan(snap.probe[role].celsius));
            assert(snap.probe[role].status==CG_READ_NO_PRESENCE && snap.probe[role].fail_count==1);
        }
    }
    assert(scenarios==15);
    printf("DS18B20 RETRY: %u SCENARIOS PASS\n",scenarios);return 0;
}
