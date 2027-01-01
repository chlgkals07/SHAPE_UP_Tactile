from glob import glob
import os

from setuptools import find_packages, setup

package_name = 'omy_pose_bringup'

setup(
    name=package_name,
    version='0.1.0',
    packages=find_packages(exclude=['test']),
    data_files=[
        ('share/ament_index/resource_index/packages', ['resource/' + package_name]),
        ('share/' + package_name, ['package.xml']),
        (os.path.join('share', package_name, 'launch'), glob('launch/*.launch.py')),
        (os.path.join('share', package_name, 'config'), glob('config/*.yaml')),
        (os.path.join('share', package_name, 'urdf'), glob('urdf/*.xacro')),
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    maintainer='SHAPE_UP_Tactile',
    maintainer_email='shape@example.com',
    description='OMY teleop and inference bringup targeting pose_3 at startup',
    license='Apache 2.0',
    entry_points={
        'console_scripts': [
            'activate_leader_teleop = omy_pose_bringup.activate_leader_teleop:main',
            'return_to_pose3 = omy_pose_bringup.return_to_pose3:main',
        ],
    },
)
