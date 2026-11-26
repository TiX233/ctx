// 转换为加速度，1/(65535/(4*2))*g, g 取 9.8
#define SC7U22_ACCL_PN4G_SEN    0.00119630731670099946593423361563f
// 转换为 pi 每秒的倍数
#define SC7U22_GYRO_PN2000_SEN  (0.0002663201727312626195046449635292f*4.0f)
#define SC7U22_GYRO_PN500_SEN   (0.0002663201727312626195046449635292f)

_async void imu_data_get(void){

    while(1){
        sc7u22_read_imu(&my_imu);
        sc7u22_trans_imu(&my_imu);
        MahonyAHRSupdateIMU(my_imu.data.gyro.pitch * SC7U22_GYRO_PN500_SEN,
                            my_imu.data.gyro.roll * SC7U22_GYRO_PN500_SEN,
                            my_imu.data.gyro.yaw * SC7U22_GYRO_PN500_SEN,
                            my_imu.data.accl.x * SC7U22_ACCL_PN4G_SEN,
                            my_imu.data.accl.y * SC7U22_ACCL_PN4G_SEN,
                            my_imu.data.accl.z * SC7U22_ACCL_PN4G_SEN);
        ltx_Topic_publish(&topic_imu_update);

        _await delay_ticks(10);
    }
}

